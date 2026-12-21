"""PREPLOOP WP4: independent grading -- the local judge, the client second opinion, sealing.

Marked `database` (a disposable head-migrated clone). Every capability call goes
through `normalize` and `ApplicationService.invoke` on the production SQL unit
of work, as `test_prep_runs_and_planner.py`'s; the grading step is the
production `PrepGradingSweep` over the production unit of work with a
deterministic fake `LocalModelPort` (never a real runtime). Every title, note,
transcript and identifier here is synthetic.

AC4.1 a span naming no transcript line is refused and nothing is stored;
AC4.2 grades stay sealed at the capability boundary -- for the prep client and
for the reviewer -- until both graders answered or the deadline passed; AC4.3
a payload's writer or platform is ignored; AC4.4 a Meeting with no transcript
is never due; AC4.5 a lease on the caller's own platform is refused; AC4.6 a
second lease while one is active is refused. Reconciliation settles, disputes,
settles by the deadline with one grader and by the operator's ruling.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from my_pa.adapters.normalization import normalize
from my_pa.application import prep_grading as prep_grading_module
from my_pa.application.file_workspace import FileWorkspaceApplication
from my_pa.application.prep_grading import PrepGradingBudget, PrepGradingSweep
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.local_model import index_reader
from my_pa.contracts.local_model import (
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.contracts.ports import PrepReviewLeaseRecord
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.operator_surface import OperatorSurface
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.meeting.prep import PrepPlatform
from my_pa.domain.meeting.prep_review import GRADE_PROMPT_VERSION, GRADE_TASK, transcript_stamps
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.prep_reviews import SqlPrepReviewRepository
from my_pa.infrastructure.persistence.tables import (
    prep_grades,
    prep_grading_failures,
    prep_review_leases,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document
from tests.database.test_embedding_chunks import MODEL
from tests.database.test_prep_runs_and_planner import (
    CLAUDE_CLIENT,
    NOW,
    OTHER_CLIENT,
    PREFIX,
    WORKSPACE,
    PrepModel,
    World,
    _canonical,
)

pytestmark = pytest.mark.database

CHATGPT_CLIENT: Final = "synthetic-chatgpt-client"
GROK_CLIENT: Final = "synthetic-grok-client"
JUDGE: Final = "judge:test"
TRANSCRIPT: Final = (
    "---\nformat: timestamped_md_v1\n---\n"
    "[00:00:05] Speaker A: opening of the synthetic meeting\n"
    "[00:01:10] Speaker B: the RFI 174 answer is due Friday\n"
    "[00:02:20] Speaker A: the crane pad decision is pending\n"
    "[00:03:30] Speaker B: a budget overrun on the slab\n"
)
RATIONALE: Final = "Synthetic rationale 5512 never shown to a reviewer"
EVIDENCE_TITLE: Final = "Synthetic evidence 7781 never shown to a reviewer"
ITEM_LINE: Final = re.compile(r"^(\d+)\. \[[^\]]*\] (.*)$")
STAMP: Final = re.compile(r"^\[(\d\d:\d\d:\d\d)\] ")


class GradeModel(PrepModel):
    """`PrepModel`, plus a grading judge that cites the lines naming each item.

    An item is covered when an excerpt line holds its title's first two words
    (unless the title holds a word of `miss`: then never);
    item 1 also cites an invented stamp (`09:09:09`), which the step must drop.
    The topics are the `budget` lines (unanticipated) and the `crane` lines
    (matched to the item about the crane pad).
    """

    def judge(self, request: JudgeRequest) -> JudgeResult:
        if request.task != GRADE_TASK:
            return super().judge(request)
        self.judgements.append(request)
        if self.judge_mode == "asleep":
            self.up = False
            raise LocalModelUnavailable("asleep")
        if self.judge_mode == "bad":
            raise LocalModelBadOutput("not json")
        if any(m in request.user for m in getattr(self, "sleep_on", ())):
            self.up = False  # the Mac went to sleep mid-pass
            raise LocalModelUnavailable("asleep")
        if any(p in request.user for p in self.poison):
            raise LocalModelUnavailable("timed out")  # the model itself is still up
        if any(g in request.user for g in self.garbled):
            raise LocalModelBadOutput("not json")
        block = request.user.split("<prep_items>\n", 1)[1].split("\n</prep_items>", 1)[0]
        excerpt = request.user.split("<excerpt>\n", 1)[1].rsplit("\n</excerpt>", 1)[0]
        lines = [
            (match.group(1), line.lower())
            for line in excerpt.splitlines()
            if (match := STAMP.match(line))
        ]
        items: list[dict[str, object]] = []
        crane: int | None = None
        for entry in block.splitlines():
            found = ITEM_LINE.match(entry)
            assert found is not None
            ordinal, title = int(found.group(1)), found.group(2).lower()
            key = " ".join(title.split()[:2])
            stamps = [stamp for stamp, text in lines if key in text]
            if any(word in title for word in getattr(self, "miss", ())):
                stamps = []
            if "crane" in title:
                crane = ordinal
            if ordinal == 1:
                stamps.append("09:09:09")  # invented: never stored
            items.append(
                {
                    "ordinal": ordinal,
                    "verdict": "covered" if stamps else "not_covered",
                    "stamps": stamps,
                    "confidence": 0.9,
                }
            )
        topics = [
            {"topic": "Budget overrun", "stamp": stamp, "importance": "high"}
            for stamp, text in lines
            if "budget" in text
        ] + [
            {"topic": "Crane pad", "stamp": stamp, "matches_ordinal": crane}
            for stamp, text in lines
            if "crane" in text
        ]
        return JudgeResult(
            output={"items": items, "topics": topics},
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="runtime-test",
            latency_ms=1,
            input_truncated=False,
        )


@dataclass
class GradeWorld(World):
    now: datetime = NOW
    self_review: frozenset[str] = frozenset()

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
            prep_review_self_platforms=self.self_review,
        )

    def grade(self, **budget: Any) -> dict[str, int]:  # noqa: ANN401
        audit = SqlAlchemyAuditSink(self.audit_engine)
        values: dict[str, Any] = {
            "max_calls": 90,
            "daytime_max_calls": 0,
            "max_seconds": 600.0,
            "window": (time(20), time(6)),
            "zone": ZoneInfo("America/New_York"),
            "deadline": timedelta(hours=72),
        }
        values.update(budget)
        sweep = PrepGradingSweep(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            model=self.model,
            judge_model=self.judge_model,
            budget=PrepGradingBudget(**values),
            clock=lambda: self.now,
        )
        return sweep.sweep(self.mine).counts

    def ready(
        self,
        start: str,
        *,
        client: str = CLAUDE_CLIENT,
        title: str = "Synthetic OAC",
        transcript: str = TRANSCRIPT,
    ) -> str:
        """A record-ready Meeting with a gradable run prepared by `client`; the run id."""
        meeting_id = str(self.meeting(start, title=title)["meeting_id"])
        data = transcript.encode()
        relative = f"{meeting_id}/transcript.md"
        target = self.root / PREFIX / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.ok(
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
        run = self.ok("prep.run.submit", _items(meeting_id), client=client)["run"]
        return str(run["run_id"])

    def reattach(self, run_id: str, transcript: str, *, version: int) -> None:
        """A new version of the run's Meeting transcript (the current one from now on)."""
        meeting_id = self.run_meeting(run_id)
        data = transcript.encode()
        relative = f"{meeting_id}/transcript-v{version}.md"
        (self.root / PREFIX / relative).write_bytes(data)
        self.ok(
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
                    "source_version": version,
                    "started_at": "2026-12-01T15:00:00Z",
                    "duration_ms": 240_000,
                    "language": "en-US",
                },
            },
        )

    def items(self, run_id: str) -> list[str]:
        meeting = self.run_meeting(run_id)
        runs = self.ok("prep.run.read", {"meeting_id": meeting})["runs"]
        run = next(r for r in runs if r["run_id"] == run_id)
        return [str(item["item_id"]) for item in run["items"]]

    def run_meeting(self, run_id: str) -> str:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(prep_grades.c.meeting_id).where(prep_grades.c.run_id == run_id)
            ).first()
        if row is not None:
            return str(row[0])
        from my_pa.infrastructure.persistence.tables import prep_runs

        with self.engine.connect() as connection:
            return str(
                connection.execute(
                    select(prep_runs.c.meeting_id).where(prep_runs.c.run_id == run_id)
                ).scalar_one()
            )

    def rule(self, payload: dict[str, Any]) -> ResponseEnvelope:
        """`prep.review.rule` from the local operator's CLI surface (the attested channel)."""
        principal = Principal(self.mine, PrincipalKind.OPERATOR, authenticated=True)
        metadata, command = normalize(
            "prep.review.rule", document(Capability.PREP_REVIEW_RULE, self.mine, payload)
        )
        return self.service().invoke(
            metadata, command, principal=principal, operator_surface=OperatorSurface.CLI
        )

    def ruled(self, payload: dict[str, Any]) -> dict[str, Any]:
        envelope = self.rule(payload)
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result

    def grades(self) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            rows = connection.execute(select(prep_grades).order_by(prep_grades.c.created_at))
            return [dict(row._mapping) for row in rows]


def _long_transcript(lines: int, *, mark: dict[int, str] | None = None) -> str:
    """`lines` utterances of ~4,400 code points each: one grading chunk per line."""
    marks = mark or {}
    body = "".join(
        f"[{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}] Speaker A: "
        f"{marks.get(n, '')} {'filler ' * 620}\n"
        for n in range(1, lines + 1)
    )
    return "---\nformat: timestamped_md_v1\n---\n" + body


def _items(meeting_id: str) -> dict[str, Any]:
    return {
        "meeting_id": meeting_id,
        "items": [
            {
                "kind": "rfi",
                "title": "RFI 174 answer due Friday",
                "rationale": RATIONALE,
                "expected_discussion": True,
                "evidence": [
                    {
                        "kind": "sharepoint",
                        "url": "https://example.invalid/sites/p/RFI-174.pdf",
                        "title": EVIDENCE_TITLE,
                        "last_modified": "2026-11-30T12:00:00Z",
                        "query_id": "spq_0123456789ab",
                    }
                ],
            },
            {
                "kind": "decision_pending",
                "title": "Crane pad decision",
                "expected_discussion": True,
            },
            {"kind": "topic", "title": "Window mockup", "expected_discussion": False},
        ],
    }


def _client_grade(items: list[str], *, crane: str = "covered", useful: int = 4) -> dict[str, Any]:
    rfi, crane_id, window = items
    return {
        "verdicts": [
            {"item_id": rfi, "verdict": "covered", "spans": [{"start": "00:01:10"}]},
            {"item_id": crane_id, "verdict": crane, "spans": [{"start": "00:02:20"}]},
            {"item_id": window, "verdict": "not_covered"},
        ],
        "unanticipated": [
            {"topic": "Budget overrun", "spans": [{"start": "00:03:30"}], "importance": "high"}
        ],
        "useful": useful,
        "useful_reasons": ["synthetic reason"],
    }


@pytest.fixture
def world(disposable_database: str, tmp_path: Path) -> Iterator[GradeWorld]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    root = tmp_path / "workspace"
    (root / PREFIX).mkdir(parents=True)
    try:
        with engine.begin() as connection:
            mine = _insert_partition(connection).principal.principal_id
            theirs = _insert_partition(connection).principal.principal_id
        yield GradeWorld(engine, audit_engine, root, mine, theirs, model=GradeModel())
    finally:
        engine.dispose()
        audit_engine.dispose()


def _lease(world: GradeWorld, client: str, run_id: str | None = None) -> dict[str, Any]:
    payload = {} if run_id is None else {"run_id": run_id}
    return world.ok("prep.review.lease", payload, client=client)


def _submit(world: GradeWorld, client: str, lease_id: str, grade: dict[str, Any]) -> dict[str, Any]:
    return world.ok("prep.review.submit", {"lease_id": lease_id, **grade}, client=client)


def _review(world: GradeWorld, run_id: str, client: str | None = None) -> dict[str, Any]:
    return world.ok("prep.review.read", {"run_id": run_id}, client=client)


# ============================================================ the local judge


def test_the_local_judge_grades_a_ready_run_and_drops_invented_spans(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    counts = world.grade()
    assert counts["runs_graded"] == 1 and counts["judge_calls"] == 1
    assert counts["spans_dropped"] == 1  # item 1's invented 09:09:09
    (grade,) = world.grades()
    assert grade["run_id"] == run_id
    assert (grade["grader_kind"], grade["grader_platform"]) == ("local_judge", None)
    assert (grade["model"], grade["runtime_version"], grade["prompt_version"]) == (
        JUDGE,
        "runtime-test",
        "prep-grade-v3",
    )
    assert grade["writer_ref"] == "my_pa:prep_grading"
    stamps = transcript_stamps(TRANSCRIPT)
    cited = [s for v in grade["verdicts"] for s in v["spans"]] + [
        s for u in grade["unanticipated"] for s in u["spans"]
    ]
    assert cited and all(s["start_seconds"] in stamps for s in cited)
    assert 9 * 3600 + 9 * 60 + 9 not in {s["start_seconds"] for s in cited}
    assert [v["verdict"] for v in grade["verdicts"]] == ["covered", "covered", "not_covered"]
    # The crane topic matched an item; the budget topic is the miss.
    assert [u["topic"] for u in grade["unanticipated"]] == ["Budget overrun"]
    assert grade["counts"]["spans_dropped"] == 1
    # prep-grade-v2's counts: nothing failed support, no second look was needed;
    # v3's: nothing split, nothing cut.
    assert {
        name: grade["counts"][name]
        for name in (
            "second_look_calls",
            "support_failed",
            "topics_matched_to_items",
            "utterances_split",
            "chars_cut",
            "truncated",
        )
    } == {
        "second_look_calls": 0,
        "support_failed": 0,
        "topics_matched_to_items": 0,
        "utterances_split": 0,
        "chars_cut": 0,
        "truncated": 0,
    }
    # precision 1.0, recall 2/3: 1 + floor(4 x 0.8333 + 0.5) = 4.
    assert grade["useful"] == 4
    # The ledger key holds: the same pass again makes no call.
    assert world.grade().get("judge_calls", 0) == 0


def test_a_pass_with_nothing_to_grade_never_touches_the_model(world: GradeWorld) -> None:
    """No ready run: no judge call and no probe (owner, 2026-12-21: no useless loads)."""
    world.model.up = False
    counts = world.grade()
    assert counts["judge_calls"] == 0
    assert "skipped_unavailable" not in counts
    assert (world.model.probes, world.model.judgements) == (0, [])


def test_a_stored_grade_refuses_update_and_delete(world: GradeWorld) -> None:
    world.ready("2026-12-01T15:00:00Z")
    world.grade()
    for statement in (
        "UPDATE knowledge.prep_grades SET useful = 1",
        "DELETE FROM knowledge.prep_grades",
    ):
        with pytest.raises(DBAPIError, match="refuses"), world.engine.begin() as connection:
            connection.execute(text(statement))
    assert len(world.grades()) == 1


def test_the_ledger_key_includes_the_prompt_version_and_the_model(
    world: GradeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.ready("2026-12-01T15:00:00Z")
    world.grade()
    monkeypatch.setattr(prep_grading_module, "GRADE_PROMPT_VERSION", "prep-grade-v4")
    assert world.grade()["runs_graded"] == 1
    world.judge_model = "judge:other"
    assert world.grade()["runs_graded"] == 1
    keys = {(g["model"], g["prompt_version"]) for g in world.grades()}
    assert keys == {
        (JUDGE, "prep-grade-v3"),
        (JUDGE, "prep-grade-v4"),
        ("judge:other", "prep-grade-v4"),
    }


def test_an_unavailable_model_leaves_the_run_ungraded_and_not_done(world: GradeWorld) -> None:
    world.ready("2026-12-01T15:00:00Z")
    world.model.judge_mode = "asleep"
    counts = world.grade()
    assert counts["model_unavailable"] == 1
    assert world.grades() == [] and world.count(prep_grading_failures) == 0
    world.model.judge_mode = "answer"
    world.model.up = True
    assert world.grade()["runs_graded"] == 1


def _failure(world: GradeWorld, run_id: str) -> tuple[int, bool, str] | None:
    with world.engine.connect() as connection:
        row = connection.execute(
            select(
                prep_grading_failures.c.attempts,
                prep_grading_failures.c.gave_up,
                prep_grading_failures.c.failure_reason,
            ).where(prep_grading_failures.c.run_id == run_id)
        ).first()
    return None if row is None else (int(row[0]), bool(row[1]), str(row[2]))


def test_a_call_that_fails_while_the_model_answers_is_counted_once_the_judge_answers(
    world: GradeWorld,
) -> None:
    """B-1: a poisoned run is counted (held until an answer proves the judge) and gives up."""
    poisoned = world.ready(
        "2026-12-01T15:00:00Z", transcript=TRANSCRIPT + "[00:04:40] Speaker A: POISON\n"
    )
    healthy = world.ready("2026-12-02T15:00:00Z")
    world.model.poison = ("POISON",)
    counts = world.grade()
    assert (counts["model_call_failed"], counts["runs_graded"]) == (1, 1)
    assert _failure(world, poisoned) == (1, False, "model_call_failed")
    for attempt in (2, 3):  # alone in its pass: its held failure is counted
        assert world.grade()["model_call_failed"] == 1
        assert _failure(world, poisoned) == (attempt, attempt == 3, "model_call_failed")
    assert world.grade().get("judge_calls", 0) == 0  # given up: left out
    assert [g["run_id"] for g in world.grades()] == [healthy]


def test_a_run_failing_late_never_blocks_the_healthy_run_behind_it(world: GradeWorld) -> None:
    """B-1, the reviewer's scenario: 59 chunks poisoned at chunk 58, ahead of a 36-chunk run."""
    long_poisoned = _long_transcript(59, mark={58: "POISON"})
    assert len(prep_grading_module.grading_chunks(long_poisoned).chunks) == 59
    poisoned = world.ready("2026-12-01T15:00:00Z", transcript=long_poisoned)
    healthy = world.ready("2026-12-02T15:00:00Z", transcript=_long_transcript(36))
    world.model.poison = ("POISON",)
    first = world.grade()
    # 57 answered calls proved the judge: the 58th call's failure is counted.
    assert (first["judge_calls"], first["model_call_failed"]) == (58, 1)
    assert first["budget_exhausted"] == 1  # the healthy run did not fit what was left
    assert _failure(world, poisoned) == (1, False, "model_call_failed")
    second = world.grade()
    # The failed run goes behind the untried one: the healthy run is graded.
    assert second["runs_graded"] == 1
    assert [g["run_id"] for g in world.grades()] == [healthy]
    for _ in range(2):
        world.grade()
    assert _failure(world, poisoned) == (3, True, "model_call_failed")
    assert world.grade().get("judge_calls", 0) == 0


def test_a_late_failure_is_counted_even_when_the_model_then_goes_down(world: GradeWorld) -> None:
    """B-1: the run's own answered calls proved the judge, so its failure counts at once."""
    poisoned = world.ready(
        "2026-12-01T15:00:00Z", transcript=_long_transcript(3, mark={3: "POISON"})
    )
    world.ready("2026-12-02T15:00:00Z", transcript=_long_transcript(2, mark={1: "SLEEP"}))
    world.model.poison = ("POISON",)
    world.model.sleep_on = ("SLEEP",)  # type: ignore[attr-defined]
    counts = world.grade()
    assert (counts["model_call_failed"], counts["model_unavailable"]) == (1, 1)
    assert _failure(world, poisoned) == (1, False, "model_call_failed")


def test_a_run_that_does_not_fit_what_is_left_is_skipped_not_the_pass(world: GradeWorld) -> None:
    """B-1: `budget_exhausted` skips the run; a smaller run behind it is still graded."""
    world.ready("2026-12-01T15:00:00Z", transcript=_long_transcript(50))
    world.ready("2026-12-02T15:00:00Z", transcript=_long_transcript(50))
    small = world.ready("2026-12-03T15:00:00Z")
    counts = world.grade()
    assert (counts["runs_graded"], counts["budget_exhausted"], counts["judge_calls"]) == (2, 1, 51)
    assert small in {g["run_id"] for g in world.grades()}


def test_a_systemic_judge_fault_counts_nothing(world: GradeWorld) -> None:
    """B-1 (PR-A D-1): two runs fail per call with no answer, and the probe fails too."""
    world.ready("2026-12-01T15:00:00Z")
    world.ready("2026-12-02T15:00:00Z")
    world.model.poison = ("Speaker",)  # every prompt, the probe's included
    counts = world.grade()
    assert (counts["systemic_failure"], counts["probe_calls"]) == (1, 1)
    assert counts["failures_uncounted"] == 2
    assert world.count(prep_grading_failures) == 0


def test_a_mostly_bad_grade_is_a_counted_failure_not_a_grade(world: GradeWorld) -> None:
    """N-3: more than half the judgements unusable: no grade is stored."""
    run_id = world.ready(
        "2026-12-01T15:00:00Z", transcript=_long_transcript(3, mark={1: "GARBLE", 2: "GARBLE"})
    )
    world.model.garbled = ("GARBLE",)
    counts = world.grade()
    assert (counts["bad_output_calls"], counts["failed_mostly_bad"]) == (2, 1)
    assert world.grades() == []
    assert _failure(world, run_id) == (1, False, "mostly_bad")


def test_a_run_over_the_whole_allowance_is_recorded_and_reopened_when_it_fits(
    world: GradeWorld,
) -> None:
    """B-4: recorded given up `over_budget` with the calls it needs; reopened once it fits."""
    run_id = world.ready("2026-12-01T15:00:00Z", transcript=_long_transcript(36))
    counts = world.grade(max_calls=30)
    assert (counts["runs_over_budget"], counts["judge_calls"]) == (1, 0)
    assert _failure(world, run_id) == (1, True, "over_budget")
    with world.engine.connect() as connection:
        needed = connection.execute(select(prep_grading_failures.c.calls_needed)).scalar_one()
    assert needed == 36
    assert world.grade(max_calls=30).get("runs_pending", 0) == 0  # left out, not re-read
    counts = world.grade(max_calls=90)
    assert (counts["over_budget_reopened"], counts["runs_graded"]) == (1, 1)


def test_over_budget_is_measured_against_the_largest_allowance(world: GradeWorld) -> None:
    """D-3 (cycle 2): a daytime allowance larger than the off-hours one is a pass it can fit."""
    run_id = world.ready("2026-12-01T15:00:00Z", transcript=_long_transcript(36))
    counts = world.grade(max_calls=30, daytime_max_calls=60)
    assert counts.get("runs_over_budget", 0) == 0
    assert counts["run_exceeds_allowance"] == 1  # an off-hours pass: skipped, not given up
    assert _failure(world, run_id) is None


def test_reopening_an_over_budget_run_keeps_its_earlier_counted_attempts(
    world: GradeWorld,
) -> None:
    """D-5 (cycle 2): the reopen takes back only the `over_budget` count itself."""
    run_id = world.ready(
        "2026-12-01T15:00:00Z", transcript=_long_transcript(36, mark={2: "POISON"})
    )
    world.model.poison = ("POISON",)
    assert world.grade()["model_call_failed"] == 1
    assert _failure(world, run_id) == (1, False, "model_call_failed")
    assert world.grade(max_calls=30)["runs_over_budget"] == 1
    assert _failure(world, run_id) == (2, True, "over_budget")
    counts = world.grade(max_calls=90)
    assert counts["over_budget_reopened"] == 1
    # The earlier counted failure stands; the poisoned call counts a second one.
    assert _failure(world, run_id) == (2, False, "model_call_failed")


def test_given_up_runs_never_starve_the_candidate_window(
    world: GradeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-3: the exclusions are applied before the limit (scaled down to 2 here)."""
    monkeypatch.setattr(prep_grading_module, "_MAX_CANDIDATES", 2)
    world.ready("2026-12-01T15:00:00Z")
    world.ready("2026-12-02T15:00:00Z")
    world.model.judge_mode = "bad"
    assert world.grade(max_attempts=1)["runs_gave_up"] == 2
    healthy = world.ready("2026-12-03T15:00:00Z")
    world.model.judge_mode = "answer"
    counts = world.grade(max_attempts=1)
    assert (counts["runs_pending"], counts["runs_graded"]) == (1, 1)
    assert [g["run_id"] for g in world.grades()] == [healthy]


def test_runs_a_reviewer_can_never_take_never_starve_its_due_list(
    world: GradeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B-3: own-platform and unmapped runs are left out before the limit (2 here)."""
    from my_pa.application import prep_review as prep_review_module

    monkeypatch.setattr(prep_review_module, "MAX_CANDIDATES", 2)
    world.ready("2026-12-01T15:00:00Z", client=CHATGPT_CLIENT)
    world.ready("2026-12-02T15:00:00Z", client=OTHER_CLIENT)
    world.ready("2026-12-03T15:00:00Z", client=CHATGPT_CLIENT)
    due_run = world.ready("2026-12-04T15:00:00Z", client=CLAUDE_CLIENT)
    due = world.ok("prep.reviews.due", {}, client=CHATGPT_CLIENT)
    assert [entry["run_id"] for entry in due["due"]] == [due_run]
    assert _lease(world, CHATGPT_CLIENT)["lease"]["run_id"] == due_run


def test_a_run_whose_every_judgement_is_bad_is_counted_and_given_up(world: GradeWorld) -> None:
    world.ready("2026-12-01T15:00:00Z")
    world.model.judge_mode = "bad"
    for attempt in (1, 2, 3):
        counts = world.grade(max_attempts=3)
        assert counts["failed_all_chunks_bad"] == 1
        with world.engine.connect() as connection:
            attempts, gave_up = connection.execute(
                select(prep_grading_failures.c.attempts, prep_grading_failures.c.gave_up)
            ).one()
        assert (attempts, gave_up) == (attempt, attempt == 3)
    assert world.grade().get("judge_calls", 0) == 0
    assert world.grades() == []


def test_a_meeting_without_a_transcript_is_never_graded_or_due(world: GradeWorld) -> None:
    """AC4.4."""
    meeting_id = str(world.meeting("2026-12-01T15:00:00Z", title="Synthetic")["meeting_id"])
    world.ok("prep.run.submit", _items(meeting_id), client=CLAUDE_CLIENT)
    assert world.grade().get("runs_pending", 0) == 0
    assert world.ok("prep.reviews.due", {}, client=CHATGPT_CLIENT)["due"] == []


def test_the_budget_and_the_daytime_rule_bound_a_pass(world: GradeWorld) -> None:
    world.ready("2026-12-01T15:00:00Z")
    world.now = NOW + timedelta(hours=14)  # 11:00 New York: daytime
    assert world.grade()["skipped_no_budget"] == 1
    world.now = NOW
    assert world.grade(max_calls=0 + 1)["runs_graded"] == 1


# ===================================================== due, lease, packet, submit


def test_a_reviewer_leases_reads_a_blind_packet_and_submits(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    due = world.ok("prep.reviews.due", {}, client=CHATGPT_CLIENT)
    assert [entry["run_id"] for entry in due["due"]] == [run_id]
    assert due["due"][0]["prep_platform"] == "claude"
    lease = _lease(world, CHATGPT_CLIENT)
    assert lease["outcome"] == "leased"
    lease_id = lease["lease"]["lease_id"]

    packet = world.ok("prep.review.packet.read", {"lease_id": lease_id}, client=CHATGPT_CLIENT)
    assert set(packet["items"][0]) == {"item_id", "ordinal", "kind", "title", "expected_discussion"}
    assert "[00:03:30] Speaker B: a budget overrun on the slab" in packet["transcript"]["text"]
    assert packet["transcript"]["next_offset"] is None
    text = repr(packet)
    for withheld in (RATIONALE, EVIDENCE_TITLE, "grade", "rationale", "evidence", "useful"):
        assert withheld not in text
    assert packet["untrusted_content"].startswith("inert_data")

    items = world.items(run_id)
    receipt = _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items))
    assert receipt["outcome"] == "submitted"
    assert "verdicts" not in repr(receipt)
    again = _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items))
    assert again["outcome"] == "replayed"
    with world.engine.connect() as connection:
        assert connection.execute(select(prep_review_leases.c.state)).scalar_one() == "submitted"
    assert world.ok("prep.reviews.due", {}, client=CHATGPT_CLIENT)["due"] == []


def test_an_owner_listed_platform_reviews_its_own_prep_and_no_other_platform_does(
    world: GradeWorld,
) -> None:
    """The owner's 2026-12-16 ruling: `chatgpt` may second-opinion a prep it wrote."""
    world.self_review = frozenset({"chatgpt"})
    own = world.ready("2026-12-01T15:00:00Z", client=CHATGPT_CLIENT)
    claude_run = world.ready("2026-12-02T15:00:00Z", client=CLAUDE_CLIENT)
    due = world.ok("prep.reviews.due", {}, client=CHATGPT_CLIENT)
    by_run = {entry["run_id"]: entry for entry in due["due"]}
    assert set(by_run) == {own, claude_run}
    assert (by_run[own]["self_review"], by_run[claude_run]["self_review"]) == (True, False)
    assert "chatgpt" in by_run[own]["eligible_reviewer_platforms"]

    lease = _lease(world, CHATGPT_CLIENT, own)
    assert lease["outcome"] == "leased"
    receipt = _submit(
        world, CHATGPT_CLIENT, lease["lease"]["lease_id"], _client_grade(world.items(own))
    )
    assert receipt["outcome"] == "submitted"
    (grade,) = (g for g in world.grades() if g["run_id"] == own)
    assert grade["grader_platform"] == "chatgpt"

    # Every platform the owner did not list keeps Q-2.
    other = world.ready("2026-12-03T15:00:00Z", client=CHATGPT_CLIENT)
    claude_due = world.ok("prep.reviews.due", {}, client=CLAUDE_CLIENT)["due"]
    assert [entry["run_id"] for entry in claude_due] == [other]
    assert claude_due[0]["self_review"] is False
    code, details = world.refused("prep.review.lease", {"run_id": claude_run}, client=CLAUDE_CLIENT)
    assert (code, details) == ("conflict", ["own_platform"])


def test_the_self_review_allowance_is_off_by_default_and_validated() -> None:
    from my_pa.domain.meeting.prep_review import parse_self_review_platforms

    assert parse_self_review_platforms("") == frozenset()
    assert parse_self_review_platforms(" chatgpt , claude,") == frozenset({"chatgpt", "claude"})
    for bad in ("other", "local", "chatgpt=1", "gpt"):
        with pytest.raises(ValueError, match="self-review platform"):
            parse_self_review_platforms(bad)


def test_a_span_outside_the_transcript_is_refused_and_nothing_stored(world: GradeWorld) -> None:
    """AC4.1."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    grade = _client_grade(world.items(run_id))
    grade["verdicts"][0]["spans"] = [{"start": "00:01:11"}]  # no line starts there
    code, details = world.refused(
        "prep.review.submit", {"lease_id": lease_id, **grade}, client=CHATGPT_CLIENT
    )
    assert (code, details) == ("invalid_request", ["span"])
    assert world.grades() == []


def test_a_payload_writer_or_platform_is_ignored(world: GradeWorld) -> None:
    """AC4.3: the grade's writer and platform come from authentication."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    forged = {
        **_client_grade(world.items(run_id)),
        "writer_ref": "forged-writer",
        "grader_platform": "claude",
        "platform": "grok",
    }
    assert _submit(world, CHATGPT_CLIENT, lease_id, forged)["outcome"] == "submitted"
    (grade,) = world.grades()
    assert grade["grader_platform"] == "chatgpt"
    assert grade["writer_ref"] == client_ref_of(
        derive_creator(CreatorKind.REMOTE_CLIENT, CHATGPT_CLIENT)
    )


def test_a_lease_on_the_callers_own_platform_is_refused(world: GradeWorld) -> None:
    """AC4.5: the preparer is never its own second opinion."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    assert world.ok("prep.reviews.due", {}, client=CLAUDE_CLIENT)["due"] == []
    code, details = world.refused("prep.review.lease", {"run_id": run_id}, client=CLAUDE_CLIENT)
    assert (code, details) == ("conflict", ["own_platform"])
    assert world.ok("prep.review.lease", {}, client=CLAUDE_CLIENT)["outcome"] == "nothing_due"
    # An unmapped client reviews nothing.
    code, details = world.refused("prep.review.lease", {}, client=OTHER_CLIENT)
    assert (code, details) == ("conflict", ["platform_unmapped"])


def test_a_second_lease_while_one_is_active_is_refused(world: GradeWorld) -> None:
    """AC4.6: one active lease per writer."""
    first = world.ready("2026-12-01T15:00:00Z")
    second = world.ready("2026-12-02T15:00:00Z")
    lease = _lease(world, CHATGPT_CLIENT, first)
    code, details = world.refused("prep.review.lease", {"run_id": second}, client=CHATGPT_CLIENT)
    assert (code, details) == ("conflict", ["lease_held"])
    held = _lease(world, CHATGPT_CLIENT)
    assert held["outcome"] == "held"
    assert held["lease"]["lease_id"] == lease["lease"]["lease_id"]
    # Another reviewer may not take the leased run, but takes the next one.
    code, details = world.refused("prep.review.lease", {"run_id": first}, client=GROK_CLIENT)
    assert (code, details) == ("conflict", ["run_leased"])
    assert _lease(world, GROK_CLIENT)["lease"]["run_id"] == second


def test_an_expired_lease_returns_the_run_to_the_queue(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    world.now = NOW + timedelta(minutes=45)
    assert _lease(world, GROK_CLIENT)["lease"]["run_id"] == run_id
    code, details = world.refused(
        "prep.review.submit",
        {"lease_id": lease_id, **_client_grade(world.items(run_id))},
        client=CHATGPT_CLIENT,
    )
    assert (code, details) == ("conflict", ["lease_expired"])
    code, details = world.refused(
        "prep.review.packet.read", {"lease_id": lease_id}, client=CHATGPT_CLIENT
    )
    assert (code, details) == ("conflict", ["lease_expired"])


def _lease_state(world: GradeWorld, lease_id: str) -> str:
    with world.engine.connect() as connection:
        return str(
            connection.execute(
                select(prep_review_leases.c.state).where(prep_review_leases.c.lease_id == lease_id)
            ).scalar_one()
        )


def test_a_refused_submit_on_a_closed_run_ends_the_lease(world: GradeWorld) -> None:
    """B-5, the reviewer's scenario: the refusal commits the lease end; no `held` loop."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()  # the local grade at T
    world.now = NOW + timedelta(hours=71, minutes=50)
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    world.now = NOW + timedelta(hours=72, minutes=1)
    code, details = world.refused(
        "prep.review.submit",
        {"lease_id": lease_id, **_client_grade(world.items(run_id))},
        client=CHATGPT_CLIENT,
    )
    assert (code, details) == ("conflict", ["review_closed"])
    assert _lease_state(world, lease_id) == "expired"  # committed with the refusal
    assert _lease(world, CHATGPT_CLIENT)["outcome"] == "nothing_due"


def test_a_held_lease_on_a_run_no_longer_due_is_never_handed_back(world: GradeWorld) -> None:
    """B-5: `lease {}` ends a held lease whose run closed, then leases the next due run."""
    closed = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    world.now = NOW + timedelta(hours=71, minutes=50)
    lease_id = _lease(world, CHATGPT_CLIENT, closed)["lease"]["lease_id"]
    nxt = world.ready("2026-12-02T15:00:00Z")
    world.now = NOW + timedelta(hours=72, minutes=1)
    answer = _lease(world, CHATGPT_CLIENT)
    assert (answer["outcome"], answer["lease"]["run_id"]) == ("leased", nxt)
    assert _lease_state(world, lease_id) == "expired"


def test_a_local_caller_reviews_nothing(world: GradeWorld) -> None:
    """B-6: a local (stdio, CLI) caller is no reviewer platform: due nothing, refused."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    due = world.ok("prep.reviews.due", {})
    assert (due["reviewer_platform"], due["eligible"], due["due"]) == ("local", False, [])
    for payload in ({}, {"run_id": run_id}):
        code, details = world.refused("prep.review.lease", payload)
        assert (code, details) == ("conflict", ["platform_unmapped"])


def test_a_ruling_stands_whatever_grade_lands_after_it(world: GradeWorld) -> None:
    """N-5: the ruling stands; D-1 (cycle 2): a ruled run is never regraded, even under
    a new ledger key (the domain precedence for a grade landing anyway is unit-tested)."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    world.now = NOW + timedelta(minutes=30)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items, crane="partial"))
    ruling = {
        "run_id": run_id,
        "verdicts": [
            {"item_id": items[0], "verdict": "covered"},
            {"item_id": items[1], "verdict": "covered"},
            {"item_id": items[2], "verdict": "not_covered"},
        ],
    }
    world.ruled(ruling)
    world.judge_model = "judge:other"  # a new ledger key
    assert world.grade().get("runs_graded", 0) == 0
    review = _review(world, run_id)
    assert (review["state"], review["settled_by"]) == ("settled", "operator_ruling")


def test_two_writers_racing_for_one_run_exactly_one_wins(world: GradeWorld) -> None:
    """The partial UNIQUE serializes concurrent leases: one lands, the other answers `False`."""
    run_id = world.ready("2026-12-01T15:00:00Z")

    def lease(writer: str) -> PrepReviewLeaseRecord:
        return PrepReviewLeaseRecord(
            lease_id=issue_identifier(IdKind.PREP_REVIEW_LEASE),
            run_id=run_id,
            writer_ref=writer,
            platform="chatgpt",
            state="active",
            created_at=NOW,
            expires_at=NOW + timedelta(minutes=45),
        )

    results: dict[str, bool] = {}
    with world.engine.connect() as first:
        transaction = first.begin()
        results["first"] = SqlPrepReviewRepository(first).insert_lease(
            world.mine, lease("writer-one")
        )

        def second() -> None:
            with world.engine.begin() as connection:
                results["second"] = SqlPrepReviewRepository(connection).insert_lease(
                    world.mine, lease("writer-two")
                )

        thread = threading.Thread(target=second)
        thread.start()
        thread.join(timeout=1.0)
        assert thread.is_alive(), "the second insert must wait on the first's index entry"
        transaction.commit()
        thread.join(timeout=10.0)
    assert results == {"first": True, "second": False}
    assert world.count(prep_review_leases) == 1


# ======================================================== sealing and reconciliation


def test_grades_stay_sealed_at_the_capability_boundary_until_both_answer(
    world: GradeWorld,
) -> None:
    """AC4.2, for the prep client (claude) and for the reviewer (chatgpt)."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    before = _review(world, run_id, CLAUDE_CLIENT)
    assert (before["state"], before["sealed"]) == ("sealed", True)
    world.grade()
    for client in (CLAUDE_CLIENT, CHATGPT_CLIENT, None):
        sealed = _review(world, run_id, client)
        # N-1: a sealed answer is the same with no grade or one: no existence, no time.
        assert sealed == before
        assert not {"grades", "agreement", "settled", "metrics", "deadline_at"} & set(sealed)
        assert "grades_received" not in sealed
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    packet = world.ok("prep.review.packet.read", {"lease_id": lease_id}, client=CHATGPT_CLIENT)
    assert "Budget overrun" not in repr(packet)  # the local judge's topic stays sealed
    assert world.ok("prep.review.disputes", {}, client=CLAUDE_CLIENT)["disputes"] == []

    world.now = NOW + timedelta(minutes=30)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(world.items(run_id)))
    for client in (CLAUDE_CLIENT, CHATGPT_CLIENT):
        unsealed = _review(world, run_id, client)
        assert unsealed["sealed"] is False
        assert {g["grader_kind"] for g in unsealed["grades"]} == {"local_judge", "client"}
        assert (unsealed["state"], unsealed["settled_by"]) == ("settled", "agreement")
        assert "evidence" not in unsealed
        metrics = unsealed["metrics"]
        assert (metrics["precision"], metrics["recall"], metrics["usefulness"]) == (
            1.0,
            0.6667,
            4.0,
        )


def test_the_deadline_with_one_grade_settles_as_single_grader(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    world.now = NOW + timedelta(hours=72) - timedelta(seconds=1)
    assert _review(world, run_id, CLAUDE_CLIENT)["state"] == "sealed"
    world.now = NOW + timedelta(hours=72)
    settled = _review(world, run_id, CLAUDE_CLIENT)
    assert (settled["state"], settled["settled_by"], settled["sealed"]) == (
        "settled",
        "single_grader",
        False,
    )
    # Closed: no longer due, and a late lease is refused.
    assert world.ok("prep.reviews.due", {}, client=CHATGPT_CLIENT)["due"] == []
    code, details = world.refused("prep.review.lease", {"run_id": run_id}, client=CHATGPT_CLIENT)
    assert (code, details) == ("conflict", ["not_due"])


def test_a_disagreement_is_disputed_until_the_operator_rules(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items, crane="partial"))
    disputed = _review(world, run_id)
    assert disputed["state"] == "disputed"
    agreement = disputed["agreement"]["items"]
    assert [entry["agree"] for entry in agreement] == [True, False, True]
    disputes = world.ok("prep.review.disputes", {}, client=CHATGPT_CLIENT)
    assert [entry["run_id"] for entry in disputes["disputes"]] == [run_id]
    # JUDGEFIX E: the disputed item's spans side by side, stamps only.
    (evidence,) = disputed["evidence"]
    assert (evidence["item_id"], evidence["ordinal"]) == (items[1], 2)
    assert (evidence["local"]["verdict"], evidence["client"]["verdict"]) == ("covered", "partial")
    assert [s["start"] for s in evidence["local"]["spans"]] == ["00:02:20"]
    assert [s["start"] for s in evidence["client"]["spans"]] == ["00:02:20"]
    assert (evidence["overlap"], evidence["gap_seconds"]) == (True, 0)
    assert "crane" not in repr(disputed["evidence"]).casefold()  # no transcript text
    assert disputes["disputes"][0]["evidence"] == disputed["evidence"]

    ruling = {
        "run_id": run_id,
        "verdicts": [
            {"item_id": items[0], "verdict": "covered"},
            {"item_id": items[1], "verdict": "partial"},
            {"item_id": items[2], "verdict": "not_covered"},
        ],
        "useful": 3,
    }
    # A remote client never rules: the ruling is attested to the local operator.
    code, _ = world.refused("prep.review.rule", ruling, client=CHATGPT_CLIENT)
    assert code == "denied"
    # Nor does a local caller without the attested operator surface.
    code, _ = world.refused("prep.review.rule", ruling)
    assert code == "denied"
    ruled = world.ruled(ruling)
    assert (ruled["outcome"], ruled["state"], ruled["settled_by"]) == (
        "ruled",
        "settled",
        "operator_ruling",
    )
    assert ruled["metrics"]["precision"] == 0.75  # (1 + 0.5) / 2
    assert "evidence" not in _review(world, run_id)  # settled: no dispute evidence
    assert world.ruled(ruling)["outcome"] == "replayed"
    assert world.ok("prep.review.disputes", {})["disputes"] == []


def test_a_disputed_run_stays_disputed_when_its_transcript_is_reversioned(
    world: GradeWorld,
) -> None:
    """D-1 (cycle 2), the reviewer's scenario: a new transcript version within the
    deadline never regrades a paired run, so the dispute stands until it is ruled."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items, crane="partial"))
    assert _review(world, run_id)["state"] == "disputed"
    world.now = NOW + timedelta(hours=4)
    world.reattach(run_id, TRANSCRIPT + "[00:04:40] Speaker A: a late correction\n", version=2)
    assert world.grade().get("runs_graded", 0) == 0  # the pair is never displaced
    review = _review(world, run_id)
    assert (review["state"], review["sealed"]) == ("disputed", False)
    disputes = world.ok("prep.review.disputes", {}, client=CHATGPT_CLIENT)
    assert [entry["run_id"] for entry in disputes["disputes"]] == [run_id]
    ruled = world.ruled(
        {
            "run_id": run_id,
            "verdicts": [
                {"item_id": items[0], "verdict": "covered"},
                {"item_id": items[1], "verdict": "partial"},
                {"item_id": items[2], "verdict": "not_covered"},
            ],
        }
    )
    assert (ruled["outcome"], ruled["settled_by"]) == ("ruled", "operator_ruling")


def _grade_as(
    world: GradeWorld, monkeypatch: pytest.MonkeyPatch, version: str, *, miss: tuple[str, ...]
) -> dict[str, int]:
    """One grading pass under prompt `version`, the judge missing items naming `miss`."""
    monkeypatch.setattr(prep_grading_module, "GRADE_PROMPT_VERSION", version)
    world.model.miss = miss  # type: ignore[attr-defined]
    try:
        return world.grade()
    finally:
        monkeypatch.setattr(prep_grading_module, "GRADE_PROMPT_VERSION", GRADE_PROMPT_VERSION)
        world.model.miss = ()  # type: ignore[attr-defined]


def test_the_newest_local_grade_is_the_one_reconciled_and_read(
    world: GradeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JUDGEFIX2 D: a run graded under v2, not yet paired, is graded again under
    v3 (a new ledger key); both rows stay, and reconciliation, `prep.review.read`
    and the disputes read compare the newest local grade (`_newest`: created_at,
    then grade id), under the existing rules."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    assert _grade_as(world, monkeypatch, "prep-grade-v2", miss=("crane",))["runs_graded"] == 1
    world.now = NOW + timedelta(hours=1)
    assert world.grade()["runs_graded"] == 1  # v3: the run was unpaired and open
    old, new = world.grades()
    assert (old["prompt_version"], new["prompt_version"]) == ("prep-grade-v2", GRADE_PROMPT_VERSION)
    assert [v["verdict"] for v in old["verdicts"]] == ["covered", "not_covered", "not_covered"]
    assert [v["verdict"] for v in new["verdicts"]] == ["covered", "covered", "not_covered"]
    assert world.grade().get("judge_calls", 0) == 0  # graded under v3: left out
    assert _review(world, run_id)["state"] == "sealed"  # one kind graded, deadline ahead
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items))  # crane covered
    review = _review(world, run_id)
    # The v3 grade agrees with the client; v2 (crane not_covered) would dispute.
    assert (review["state"], review["settled_by"]) == ("settled", "agreement")
    assert [e["local_verdict"] for e in review["agreement"]["items"]] == [
        "covered",
        "covered",
        "not_covered",
    ]
    assert "evidence" not in review
    # The read lists every stored grade; the older local one is kept, not rewritten.
    assert sorted((g["grader_kind"], g["prompt_version"]) for g in review["grades"]) == [
        ("client", "client-grade-v1"),
        ("local_judge", "prep-grade-v2"),
        ("local_judge", GRADE_PROMPT_VERSION),
    ]
    assert world.ok("prep.review.disputes", {}, client=CHATGPT_CLIENT)["disputes"] == []


def test_a_disputed_v2_pair_is_never_regraded_under_v3(
    world: GradeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """JUDGEFIX2 D: an already paired run follows the existing rule (D-1): a new
    prompt version never displaces a disputed pair; it stays disputed on v2."""
    run_id = world.ready("2026-12-01T15:00:00Z")
    _grade_as(world, monkeypatch, "prep-grade-v2", miss=("crane",))
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items))
    assert _review(world, run_id)["state"] == "disputed"
    world.now = NOW + timedelta(hours=1)
    assert world.grade().get("judge_calls", 0) == 0  # paired: never regraded
    assert {g["prompt_version"] for g in world.grades() if g["grader_kind"] == "local_judge"} == {
        "prep-grade-v2"
    }
    review = _review(world, run_id)
    assert review["state"] == "disputed"
    (evidence,) = review["evidence"]
    assert (evidence["local"]["verdict"], evidence["client"]["verdict"]) == (
        "not_covered",
        "covered",
    )


def test_a_long_single_stamp_utterance_is_graded_whole(world: GradeWorld) -> None:
    """JUDGEFIX2: through the real read (its `character_count`, code points),
    a ~20,000-code-point utterance on one stamp is split, not cut, and the item
    discussed at its end is credited to that stamp."""
    filler = "Synthetic filler sentence número uno for the long block. " * 340
    transcript = (
        TRANSCRIPT + f"[00:12:31] Speaker C: {filler}The crane pad decision is final now.\n"
    ).replace("[00:02:20] Speaker A: the crane pad decision is pending\n", "")
    run_id = world.ready("2026-12-01T15:00:00Z", transcript=transcript)
    counts = world.grade()
    assert counts["runs_graded"] == 1
    (grade,) = world.grades()
    assert grade["run_id"] == run_id
    assert (
        grade["counts"]["utterances_split"],
        grade["counts"]["chars_cut"],
        grade["counts"]["truncated"],
    ) == (1, 0, 0)
    crane = grade["verdicts"][1]
    assert crane["verdict"] == "covered"
    assert [s["start_seconds"] for s in crane["spans"]] == [12 * 60 + 31]


def test_an_agreeing_run_cannot_be_ruled(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    items = world.items(run_id)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(items))
    envelope = world.rule(
        {"run_id": run_id, "verdicts": [{"item_id": i, "verdict": "covered"} for i in items]}
    )
    assert envelope.error is not None
    assert (envelope.error.code.value, list(envelope.error.safe_details)) == (
        "conflict",
        ["not_disputed"],
    )


# ================================================================ isolation


def test_another_principal_reaches_no_run_grade_or_lease(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    theirs = world.theirs
    assert world.ok("prep.reviews.due", {}, principal_id=theirs, client=GROK_CLIENT)["due"] == []
    code, _ = world.refused("prep.review.read", {"run_id": run_id}, principal_id=theirs)
    assert code == "not_found"
    code, _ = world.refused(
        "prep.review.packet.read",
        {"lease_id": lease_id},
        principal_id=theirs,
        client=CHATGPT_CLIENT,
    )
    assert code == "not_found"
    assert world.ok("prep.review.disputes", {}, principal_id=theirs)["disputes"] == []


def test_meetings_context_and_the_plan_read_are_unchanged_by_grading(world: GradeWorld) -> None:
    run_id = world.ready("2026-12-01T15:00:00Z")
    meeting_id = world.run_meeting(run_id)

    def context() -> str:
        return _canonical(world.ok("meetings.context.read", {"meeting_ids": [meeting_id]}))

    def plan() -> dict[str, Any]:
        return world.ok("prep.plan.read", {"meeting_id": meeting_id})

    plan()  # the first read stores the plan's version 1
    before, plan_before = context(), plan()
    assert plan_before["version_created"] is False
    world.grade()
    lease_id = _lease(world, CHATGPT_CLIENT)["lease"]["lease_id"]
    world.now = NOW + timedelta(minutes=30)
    _submit(world, CHATGPT_CLIENT, lease_id, _client_grade(world.items(run_id)))
    world.now = NOW
    assert context() == before
    assert plan() == plan_before
