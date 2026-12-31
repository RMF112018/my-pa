"""PREPLOOP WP2/WP3: prep runs and the series-aware planner on a real database.

Marked `database` (a disposable head-migrated clone). Every call goes through
`normalize` and `ApplicationService.invoke` on the production SQL unit of work,
with a real files workspace for transcripts, the production index reader and a
deterministic fake `LocalModelPort` (never a real runtime). The extraction
step is the production `PrepExtractionSweep` over the production unit of work.
Every title, note, transcript and identifier here is synthetic.

AC2.1 a run is stored with its server-derived platform and writer, its items
and evidence, and its rendering is the Meeting's new prep version; AC2.2 a
foreign or absent my-pa evidence id is refused and nothing is stored, and the
same manifest again is replayed; AC2.3 a `meetings.update` prep still works
and reads `ungradable`. AC3.1 a series with three recorded prior occurrences
plans from the newest three, with identifiers and spans; AC3.2 the plan read
never calls the judge and shows `extraction_pending` until the step fills the
ledger; AC3.3 refine records the terms and bumps the version; AC3.4 bounds.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import DBAPIError

from my_pa.adapters.normalization import normalize
from my_pa.application import meeting_prep as meeting_prep_module
from my_pa.application.errors import ApplicationError
from my_pa.application.file_workspace import FileWorkspaceApplication
from my_pa.application.meeting_prep import MAX_PLAN_DOCUMENT_BYTES
from my_pa.application.prep_extraction import PrepExtractionBudget, PrepExtractionSweep
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.local_model import index_reader
from my_pa.contracts.local_model import (
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.contracts.ports import NotebookMeetingInput
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.meeting.notebook import NotebookMeeting
from my_pa.domain.meeting.notebook_enriched import build_coded_notebook
from my_pa.domain.meeting.prep import (
    MAX_BRIEF_CHARACTERS,
    PrepPlatform,
    PrepRunRequest,
    render_prep_markdown,
)
from my_pa.domain.meeting.prep_plan import DEFAULT_MAX_EXTRACTION_ATTEMPTS
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.tables import (
    meeting_prep_versions,
    prep_extractions,
    prep_items,
    prep_plans,
    prep_runs,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document
from tests.database.communications_search_world import World as MailWorld
from tests.database.test_embedding_chunks import MODEL, FakeModel, seed_task, sweeper
from tests.meeting_notebook_fixtures import notebook_pdf

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 6, 2, tzinfo=UTC)  # 21:00 America/New_York: off-hours
WORKSPACE: Final = "mcp"
PREFIX: Final = "My PA/Meetings"
JUDGE: Final = "judge:test"
CLAUDE_CLIENT: Final = "synthetic-claude-client"
OTHER_CLIENT: Final = "synthetic-unmapped-client"
SERIES_TITLE: Final = "Synthetic OAC weekly"

#: The prior occurrences, oldest first; the newest three are the history.
PRIOR_STARTS: Final = (
    "2026-11-05T15:00:00Z",
    "2026-11-12T15:00:00Z",
    "2026-11-19T15:00:00Z",
    "2026-11-26T15:00:00Z",
)
UPCOMING_START: Final = "2026-12-10T15:00:00Z"


def _notes(week: int) -> str:
    return (
        f"Week {week} notes.\n\n"
        f"Action: Contractor to answer RFI {170 + week} by Friday.\n\n"
        f"Constraint CS.{week} still blocks the slab pour. TBR-ST {40 + week} reviewed."
    )


def _transcript(week: int) -> bytes:
    return (
        "---\nformat: timestamped_md_v1\n---\n"
        f"[00:00:05] Speaker A: opening of week {week}\n"
        f"[00:01:10] Speaker B: submittal 03 30 00-{week} is still pending review\n"
        f"[00:02:20] Speaker A: decision on the crane pad is pending\n"
    ).encode()


class PrepModel(FakeModel):
    """The fake model, plus a judge that quotes each excerpt's `Action:` and `pending` lines."""

    def __init__(self) -> None:
        super().__init__()
        self.judgements: list[JudgeRequest] = []
        self.judge_mode = "answer"
        #: Excerpt substrings whose chunks time out while the model stays up (S-1).
        self.poison: tuple[str, ...] = ()
        #: Excerpt substrings whose chunks answer unusable output.
        self.garbled: tuple[str, ...] = ()

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.judgements.append(request)
        excerpt = request.user.split("<excerpt>\n", 1)[1].rsplit("\n</excerpt>", 1)[0]
        if self.judge_mode == "asleep":
            self.up = False  # the Mac went to sleep: `available()` now says so too
            raise LocalModelUnavailable("asleep")
        if self.judge_mode == "unavailable" or any(p in excerpt for p in self.poison):
            raise LocalModelUnavailable("timed out")  # the model itself is still up
        if self.judge_mode == "bad" or any(p in excerpt for p in self.garbled):
            raise LocalModelBadOutput("not json")
        items: list[dict[str, object]] = []
        for line in excerpt.splitlines():
            if "Action:" in line:
                quote = line.split("Action:", 1)[1].strip()
                items.append({"kind": "open_action_item", "title": quote, "quote": quote})
            elif "decision" in line and "pending" in line:
                quote = line.split(": ", 1)[1]
                items.append({"kind": "pending_decision", "title": quote, "quote": quote})
            elif "Invent" in line:
                items.append({"kind": "unresolved_topic", "title": "x", "quote": "not in text"})
        return JudgeResult(
            output={"items": items},
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="runtime-test",
            latency_ms=1,
            input_truncated=False,
        )


@dataclass
class World:
    engine: Engine
    audit_engine: Engine
    root: Path
    mine: str
    theirs: str
    model: PrepModel = field(default_factory=PrepModel)
    judge_model: str = JUDGE

    def service(self, *, composed: bool = True) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            communications_enabled=True,
            file_workspace=FileWorkspaceApplication(store=store, workspace_id=WORKSPACE),
            meeting_transcripts_workspace_id=WORKSPACE,
            meeting_transcripts_prefix=PREFIX,
            local_model=self.model if composed else None,
            local_model_embed_model=MODEL,
            semantic_index=index_reader(self.engine) if composed else None,
            local_model_judge_model=self.judge_model,
            prep_client_platforms={CLAUDE_CLIENT: PrepPlatform.CLAUDE},
            prep_extraction_enabled=True,
        )

    def call(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        principal_id: str | None = None,
        client: str | None = None,
        composed: bool = True,
        withhold: tuple[str, ...] = (),
    ) -> ResponseEnvelope:
        principal_id = principal_id or self.mine
        principal = Principal(principal_id, PrincipalKind.OPERATOR, authenticated=True)
        capability = Capability(name)
        metadata, command = normalize(name, document(capability, principal_id, payload))
        service = self.service(composed=composed)
        if client is None:
            return service.invoke(metadata, command, principal=principal)
        grants = frozenset(
            (Capability(granted), sorted(permitted_purposes(Capability(granted)))[0])
            for granted in (
                name,
                "prep.plan.read",
                "prep.run.read",
                "meetings.read",
                "meetings.record.read",
                "tasks.read",
                "communications.read",
                "communications.search",
            )
            if granted not in withhold
        )
        return service.invoke(
            metadata,
            command,
            principal=principal,
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=grants,
            authenticated_client_id=client,
        )

    def ok(self, name: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        envelope = self.call(name, payload, **kwargs)
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result

    def refused(self, name: str, payload: dict[str, Any], **kwargs: Any) -> tuple[str, list[str]]:  # noqa: ANN401
        try:
            envelope = self.call(name, payload, **kwargs)
        except ApplicationError as error:
            return error.code.value, [detail.value for detail in error.safe_details]
        assert envelope.error is not None, name
        error_document = envelope.to_canonical_dict()["error"]
        assert isinstance(error_document, dict)
        return str(error_document["code"]), list(error_document.get("safe_details") or [])

    # ---- fixtures -------------------------------------------------------------------

    def meeting(
        self,
        start: str,
        *,
        title: str = SERIES_TITLE,
        series_id: str | None = None,
        series_title: str | None = None,
        notes: str | None = None,
        principal_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "title": title,
            "start_at": start,
            "timezone_name": "UTC",
            "idempotency_key": issue_identifier(IdKind.CORRELATION),
        }
        if series_id is not None:
            payload["meeting_series_id"] = series_id
        if series_title is not None:
            payload["series_title"] = series_title
        if notes is not None:
            payload["notes_markdown"] = notes
        return self.ok("meetings.create", payload, principal_id=principal_id)["meeting"]

    def attach(self, meeting_id: str, data: bytes) -> dict[str, Any]:
        relative = f"{meeting_id}/transcript.md"
        target = self.root / PREFIX / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return self.ok(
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
                    "started_at": "2026-11-26T15:00:00Z",
                    "duration_ms": 180_000,
                    "language": "en-US",
                },
            },
        )

    def series(self) -> tuple[str, list[str]]:
        """Four recorded prior occurrences (notes and transcript) and the upcoming one."""
        first = self.meeting(PRIOR_STARTS[0], series_title=SERIES_TITLE, notes=_notes(1))
        series_id = str(first["meeting_series_id"])
        prior = [str(first["meeting_id"])]
        for week, start in enumerate(PRIOR_STARTS[1:], start=2):
            created = self.meeting(start, series_id=series_id, notes=_notes(week))
            prior.append(str(created["meeting_id"]))
        for week, meeting_id in enumerate(prior, start=1):
            self.attach(meeting_id, _transcript(week))
        upcoming = str(self.meeting(UPCOMING_START, series_id=series_id)["meeting_id"])
        return upcoming, prior

    def sweep(self, *, monotonic: Any = None, **budget: Any) -> dict[str, int]:  # noqa: ANN401
        audit = SqlAlchemyAuditSink(self.audit_engine)
        values: dict[str, Any] = {
            "max_calls": 120,
            "daytime_max_calls": 20,
            "max_seconds": 600.0,
            "horizon_days": 7,
            "window": (time(20), time(6)),
            "zone": ZoneInfo("America/New_York"),
        }
        values.update(budget)
        sweep = PrepExtractionSweep(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            model=self.model,
            judge_model=self.judge_model,
            budget=PrepExtractionBudget(**values),
            clock=lambda: NOW,
            **({} if monotonic is None else {"monotonic": monotonic}),
        )
        return sweep.sweep(self.mine).counts

    def ledger(self) -> list[tuple[str, str, int, str | None]]:
        """Every ledger row as (record version, state, attempts, reason), oldest first."""
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(
                    prep_extractions.c.source_version_id,
                    prep_extractions.c.state,
                    prep_extractions.c.attempts,
                    prep_extractions.c.failure_reason,
                ).order_by(prep_extractions.c.created_at, prep_extractions.c.extraction_id)
            ).all()
        return [(row[0], row[1], row[2], row[3]) for row in rows]

    def count(self, table: Any) -> int:  # noqa: ANN401
        with self.engine.connect() as connection:
            return int(connection.execute(select(func.count()).select_from(table)).scalar_one())

    def prep_digest(self, meeting_id: str) -> str | None:
        meeting = self.ok("meetings.read", {"meeting_id": meeting_id})["meeting"]
        prep = meeting.get("prep")
        return None if prep is None else str(prep["content_sha256"])


@pytest.fixture
def world(disposable_database: str, tmp_path: Path) -> Iterator[World]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    root = tmp_path / "workspace"
    (root / PREFIX).mkdir(parents=True)
    try:
        with engine.begin() as connection:
            mine = _insert_partition(connection).principal.principal_id
            theirs = _insert_partition(connection).principal.principal_id
        yield World(engine, audit_engine, root, mine, theirs)
    finally:
        engine.dispose()
        audit_engine.dispose()


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


# ============================================================== WP3: the planner


def test_a_series_with_three_recorded_prior_occurrences_plans_from_them(world: World) -> None:
    """AC3.1: history, identifiers with spans, pending extraction, queries, versions."""
    upcoming, prior = world.series()

    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})

    assert plan["version"] == 1 and plan["version_created"] is True
    assert str(plan["plan_id"]).startswith("pplan_")
    history = plan["history_basis"]
    assert history["basis"] == "series"
    assert [o["meeting_id"] for o in history["occurrences"]] == prior[:0:-1]
    assert history["occurrences_total"] == 4 and history["truncated"] is True
    newest = history["occurrences"][0]
    assert newest["notes"]["excerpt"]["text"] == _notes(4)
    assert "submittal 03 30 00-4" in newest["transcript"]["excerpt"]["text"]

    identifiers = {entry["identifier"]: entry for entry in plan["carry_forward"]["identifiers"]}
    assert {"rfi:174", "constraint:CS.4", "tbr_st:44"} <= set(identifiers)
    assert "rfi:171" not in identifiers  # the oldest occurrence is outside the three
    span = identifiers["rfi:174"]["occurrences"][0]
    assert span["meeting_id"] == prior[3] and span["source"] == "notes"
    assert _notes(4)[span["start_char"] : span["end_char"]] == "RFI 174"
    submittals = [e for e in identifiers.values() if e["kind"] == "submittal"]
    assert submittals
    spoken = submittals[0]["occurrences"][0]
    assert spoken["source"] == "transcript" and spoken["offset_seconds"] == 70

    carry = plan["carry_forward"]
    assert carry["extraction_state"] == "pending"
    assert len(carry["extraction_pending"]) == 6  # notes and transcript of three
    assert carry["extracted"] == []
    assert plan["sharepoint_queries"] and all(
        q["query_id"].startswith("spq_") for q in plan["sharepoint_queries"]
    )
    assert plan["lessons_applied"] == [] and plan["lessons_shadow"] == []
    assert plan["versions"]["extraction"]["prompt_version"] == "prep-extract-v1"
    assert plan["versions"]["extraction"]["judge_model"] == JUDGE
    assert plan["untrusted_content"].startswith("inert_data")
    # AC3.4: the whole plan within its stated byte bound.
    assert len(_canonical(plan).encode()) < MAX_PLAN_DOCUMENT_BYTES


def test_the_plan_read_never_calls_the_judge_and_embeds_only_before_the_transaction(
    world: World,
) -> None:
    """AC3.2: no judgement on a plan read; the topic vectors come from the embed hook."""
    upcoming, _ = world.series()
    seed_task(world.engine, world.mine, "Synthetic crane pad", "pending decision")
    sweeper(world.engine, world.model).sweep(world.mine)
    world.model.texts.clear()

    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})

    assert world.model.judgements == []
    semantic = plan["myp_searches"]["semantic"]
    assert semantic["state"] == "searched"
    assert semantic["include_derived"] is False
    assert "meeting_prep" not in semantic["searched_kinds"]
    topic_ids = {topic["topic_id"] for topic in plan["topics"]}
    assert semantic["results"]
    for result in semantic["results"]:
        assert result["topic_id"] in topic_ids
        assert all(hit["topic_id"] == result["topic_id"] for hit in result["hits"])
        assert len(result["hits"]) <= 5
    # One embed call for the topics, issued by the pre-transaction hook.
    assert world.model.texts == [topic["text"] for topic in plan["topics"][:8]]


def test_a_sleeping_model_answers_unavailable_and_never_blocks(world: World) -> None:
    upcoming, _ = world.series()
    world.model.up = False

    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})

    assert plan["myp_searches"]["semantic"]["state"] == "unavailable"
    assert world.model.judgements == []
    composed_off = world.ok("prep.plan.read", {"meeting_id": upcoming}, composed=False)
    assert composed_off["myp_searches"]["semantic"]["state"] == "not_composed"


def test_an_unchanged_plan_is_the_same_version_and_a_change_is_the_next(world: World) -> None:
    """Plan versioning: content-addressed per Meeting, one `plan_id`."""
    upcoming, prior = world.series()
    first = world.ok("prep.plan.read", {"meeting_id": upcoming})
    again = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert (again["version"], again["version_created"]) == (1, False)
    assert again["content_sha256"] == first["content_sha256"]

    version = world.ok("meetings.read", {"meeting_id": prior[3]})["meeting"]["version"]
    world.ok(
        "meetings.update",
        {
            "meeting_id": prior[3],
            "expected_version": version,
            "idempotency_key": issue_identifier(IdKind.CORRELATION),
            "notes_mode": "replace",
            "notes_markdown": _notes(4) + "\n\nAction: Owner to confirm RFI 199.",
        },
    )
    changed = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert (changed["plan_id"], changed["version"]) == (first["plan_id"], 2)
    assert world.count(prep_plans) == 2


def test_refine_records_the_terms_searches_them_and_bumps_the_version(world: World) -> None:
    """AC3.3."""
    upcoming, _ = world.series()
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})

    refined = world.ok(
        "prep.plan.refine", {"plan_id": plan["plan_id"], "terms": ["tower crane", "RFI 174"]}
    )

    assert refined["plan_id"] == plan["plan_id"] and refined["version"] == 2
    assert refined["refine_terms"] == ["tower crane", "RFI 174"]
    kinds = {(t["kind"], t["text"]) for t in refined["topics"]}
    assert ("refine_term", "tower crane") in kinds
    assert any(q["text"].startswith("tower crane") for q in refined["sharepoint_queries"])
    # A plain read now keeps the terms.
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["refine_terms"] == [
        "tower crane",
        "RFI 174",
    ]
    assert world.refused(
        "prep.plan.refine", {"plan_id": plan["plan_id"], "terms": [f"t{n}" for n in range(11)]}
    ) == ("invalid_request", ["terms"])
    assert world.refused("prep.plan.refine", {"plan_id": plan["plan_id"], "terms": []}) == (
        "invalid_request",
        ["terms"],
    )


def test_the_extraction_step_fills_the_ledger_and_the_plan_shows_it(world: World) -> None:
    upcoming, prior = world.series()

    counts = world.sweep()

    assert counts["off_hours"] == 1
    assert counts["records_extracted"] == 6 and counts["judge_calls"] == 6
    assert world.count(prep_extractions) == 6
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    carry = plan["carry_forward"]
    assert carry["extraction_state"] == "complete" and carry["extraction_pending"] == []
    titles = {(item["kind"], item["title"]) for item in carry["extracted"]}
    assert ("open_action_item", "Contractor to answer RFI 174 by Friday.") in titles
    assert ("pending_decision", "decision on the crane pad is pending") in titles
    action = next(item for item in carry["extracted"] if item["title"].endswith("174 by Friday."))
    span = action["spans"][0]
    assert _notes(4)[span["start_char"] : span["end_char"]] == (
        "Contractor to answer RFI 174 by Friday."
    )
    assert any(t["kind"] == "open_action_item" for t in plan["topics"])
    # The plan read itself still never judged.
    judged = len(world.model.judgements)
    world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert len(world.model.judgements) == judged
    # A second pass finds nothing left to do.
    assert world.sweep().get("records_extracted", 0) == 0
    assert prior


def test_a_new_judge_model_or_prompt_version_extracts_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ledger keying: (record version, model, prompt version)."""
    upcoming, _ = world.series()
    world.sweep()
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"][
        "extraction_state"
    ] == ("complete")

    world.judge_model = "judge:other"
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"][
        "extraction_state"
    ] == ("pending")
    assert world.sweep()["records_extracted"] == 6

    import my_pa.application.meeting_prep as planner
    import my_pa.application.prep_extraction as step

    monkeypatch.setattr(planner, "EXTRACTION_PROMPT_VERSION", "prep-extract-v2")
    monkeypatch.setattr(step, "EXTRACTION_PROMPT_VERSION", "prep-extract-v2")
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"][
        "extraction_state"
    ] == ("pending")
    assert world.sweep()["records_extracted"] == 6
    assert world.count(prep_extractions) == 18


def test_a_sleeping_model_ends_the_pass_and_counts_no_attempt(world: World) -> None:
    """S-1: a true `LocalModelUnavailable` (the model down by `available()` too) is uncounted."""
    world.series()
    world.model.judge_mode = "asleep"
    counts = world.sweep()
    assert counts["model_unavailable"] == 1 and counts["judge_calls"] == 1
    assert counts.get("records_failed", 0) == 0
    assert world.count(prep_extractions) == 0
    # Awake again, the same first record is extracted with no attempt against it.
    world.model.judge_mode, world.model.up = "answer", True
    assert world.sweep()["records_extracted"] == 6
    assert {state for _, state, _, _ in world.ledger()} == {"complete"}


def test_a_record_whose_every_chunk_is_bad_is_a_counted_attempt_not_complete(
    world: World,
) -> None:
    """Nit: all-bad output is never cached as complete; after 3 attempts it is given up."""
    upcoming, _ = world.series()
    world.model.judge_mode = "bad"
    counts = world.sweep()
    assert counts["bad_output_chunks"] == 6 and counts.get("records_extracted", 0) == 0
    assert counts["records_failed"] == 6 and counts["failed_all_chunks_bad"] == 6
    assert {(state, attempts, reason) for _, state, attempts, reason in world.ledger()} == {
        ("failed", 1, "all_chunks_bad")
    }
    world.sweep()
    assert world.sweep()["records_gave_up"] == 6
    assert {(state, attempts) for _, state, attempts, _ in world.ledger()} == {("gave_up", 3)}
    assert world.sweep().get("judge_calls", 0) == 0  # nothing left to try
    carry = world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"]
    assert carry["extraction_state"] == "gave_up"
    assert {(e["state"], e["reason"]) for e in carry["extraction_pending"]} == {
        ("gave_up", "all_chunks_bad")
    }


def _replace_notes(world: World, meeting_id: str, notes: str) -> None:
    version = world.ok("meetings.read", {"meeting_id": meeting_id})["meeting"]["version"]
    world.ok(
        "meetings.update",
        {
            "meeting_id": meeting_id,
            "expected_version": version,
            "idempotency_key": issue_identifier(IdKind.CORRELATION),
            "notes_mode": "replace",
            "notes_markdown": notes,
        },
    )


def _long_notes(paragraphs: int, marker: str = "") -> str:
    """Notes of `paragraphs` chunks (each paragraph alone fills most of one chunk)."""
    return "\n\n".join(
        f"Paragraph {n}{marker if n == paragraphs - 1 else ''}. " + "x" * 5000
        for n in range(paragraphs)
    )


def test_a_record_with_some_bad_chunks_is_stored_complete_and_counted(world: World) -> None:
    _, prior = world.series()
    _replace_notes(world, prior[3], _long_notes(2, marker=" GARBLED"))
    world.model.garbled = ("GARBLED",)
    counts = world.sweep()
    assert counts["records_extracted"] == 6 and counts["bad_output_chunks"] == 1
    with world.engine.connect() as connection:
        bad = connection.execute(select(prep_extractions.c.bad_output_chunks)).scalars().all()
    assert sorted(bad) == [0, 0, 0, 0, 0, 1]
    assert sorted(state for _, state, _, _ in world.ledger()) == ["complete"] * 6


def test_a_record_that_keeps_timing_out_no_longer_blocks_the_queue(world: World) -> None:
    """S-1, the reviewer's scenario: the poisoned first record, three passes in a row.

    Before the fix each pass ended on the first record (`model_unavailable`,
    one judge call, nothing stored) and the healthy records after it were never
    reached. Now the per-call failure (the model still up) is a counted attempt,
    the pass moves on, and the third failure gives the record up.
    """
    upcoming, prior = world.series()
    world.model.poison = ("Week 4 notes",)  # the newest occurrence's notes: first in order

    first = world.sweep()
    assert first["model_call_failed"] == 1 and first["records_failed"] == 1
    assert first["records_extracted"] == 5  # the healthy records behind it are reached
    assert first.get("model_unavailable", 0) == 0
    poisoned = next(v for v, state, _, _ in world.ledger() if state == "failed")
    # The next passes try only the failed record, after any untried ones.
    second = world.sweep()
    assert (second["judge_calls"], second.get("records_gave_up", 0)) == (1, 0)
    third = world.sweep()
    assert third["records_gave_up"] == 1
    assert (poisoned, "gave_up", 3, "model_call_failed") in world.ledger()
    assert world.sweep().get("judge_calls", 0) == 0

    carry = world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"]
    assert carry["extraction_state"] == "gave_up"
    assert carry["extraction_pending"] == [
        {
            "meeting_id": prior[3],
            "source": "notes",
            "source_version_id": poisoned,
            "state": "gave_up",
            "attempts": 3,
            "reason": "model_call_failed",
            # WP-CITE: a read answer cites each record it names.
            "citation": f"Notes from the meeting {SERIES_TITLE} at 10:00 AM on 11/26/2026",
            "citation_tag": f"[{prior[3]} | Notes from the meeting {SERIES_TITLE}"
            " at 10:00 AM on 11/26/2026]",
        }
    ]
    assert len(carry["extracted"]) >= 1


def test_a_missing_judge_model_never_gives_the_queue_up(world: World) -> None:
    """D-1: every judge call failing while the server answers is systemic, never counted.

    The reviewer's scenario: the judge model not pulled (HTTP 404) while
    `/api/version` still answers. Each pass fails two records, probes the judge,
    the probe fails too, and the pass ends with nothing counted; once the model
    is pulled, every record extracts.
    """
    upcoming, _ = world.series()
    world.model.judge_mode = "unavailable"  # every judge call fails; the server is up
    for _ in range(DEFAULT_MAX_EXTRACTION_ATTEMPTS + 2):
        counts = world.sweep()
        assert counts["systemic_failure"] == 1 and counts["failures_uncounted"] == 2
        assert (counts["judge_calls"], counts["probe_calls"]) == (3, 1)
        assert counts.get("records_failed", 0) == 0
    assert world.ledger() == []
    carry = world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"]
    assert carry["extraction_state"] == "pending"
    assert {entry["state"] for entry in carry["extraction_pending"]} == {"not_extracted"}

    world.model.judge_mode = "answer"  # the model is pulled
    assert world.sweep()["records_extracted"] == 6
    assert {state for _, state, _, _ in world.ledger()} == {"complete"}


def test_two_poisoned_records_first_are_counted_once_the_probe_answers(world: World) -> None:
    """D-1: an answered probe proves the judge works, so the records' failures count."""
    world.series()
    world.model.poison = ("Week 4 notes", "opening of week 4")  # the first two in order
    counts = world.sweep(max_calls=3)  # the two poisoned records and the probe
    assert counts.get("systemic_failure", 0) == 0
    assert (counts["judge_calls"], counts["probe_calls"], counts["records_failed"]) == (3, 1, 2)
    assert sorted((state, attempts) for _, state, attempts, _ in world.ledger()) == [
        ("failed", 1),
        ("failed", 1),
    ]


def test_a_gave_up_record_is_tried_afresh_after_the_cool_down(world: World) -> None:
    """D-1: `gave_up` older than the retry hours is cleared and the record tried again."""
    world.series()
    world.model.poison = ("Week 4 notes",)
    world.sweep(max_calls=1, max_attempts=1)  # one call, one attempt: given up at once
    assert [(state, attempts) for _, state, attempts, _ in world.ledger()] == [("gave_up", 1)]
    world.model.poison = ()

    _age_ledger(world, hours=23)  # inside the window: still given up
    assert world.sweep(max_calls=1).get("gave_up_cleared", 0) == 0
    assert ("gave_up", 1) in [(state, attempts) for _, state, attempts, _ in world.ledger()]

    _age_ledger(world, hours=2)  # 25 hours now: cleared, attempts reset, extracted
    counts = world.sweep(max_calls=120)
    assert counts["gave_up_cleared"] == 1
    assert {(state, attempts) for _, state, attempts, _ in world.ledger()} == {("complete", 1)}


def _age_ledger(world: World, *, hours: int) -> None:
    """Move every `gave_up` row's `updated_at` (and `created_at`) back by `hours`."""
    shift = timedelta(hours=hours)
    with world.engine.begin() as connection:
        connection.execute(
            update(prep_extractions)
            .where(prep_extractions.c.state == "gave_up")
            .values(
                created_at=prep_extractions.c.created_at - shift,
                updated_at=prep_extractions.c.updated_at - shift,
            )
        )


def test_a_failed_record_is_tried_after_the_untried_ones(world: World) -> None:
    """S-1 ordering: a counted failure moves the record behind every untried record."""
    world.series()
    world.model.poison = ("Week 4 notes",)
    world.sweep(max_calls=1)  # one call: the poisoned record, now failed once
    assert [(state, attempts) for _, state, attempts, _ in world.ledger()] == [("failed", 1)]
    world.model.poison = ()
    world.model.judgements.clear()
    world.sweep(max_calls=5)
    excerpts = [request.user for request in world.model.judgements]
    assert len(excerpts) == 5
    assert all("Week 4 notes" not in user for user in excerpts)  # untried ones first


def test_the_deadline_counts_only_against_the_record_that_outlasted_the_pass(
    world: World,
) -> None:
    """S-1: the first record alone running the pass out of seconds is a counted attempt.

    D2-1: it has started once it made a judge call, so it is two chunks long and
    the deadline falls at its second.
    """
    _, prior = world.series()
    _replace_notes(world, prior[3], _long_notes(2))  # two chunks, first in order
    ticks = iter([0.0, 0.0, 1000.0])  # the start, its first chunk, then past the deadline
    counts = world.sweep(monotonic=lambda: next(ticks, 1000.0))
    assert counts["deadline_reached"] == 1 and counts["failed_deadline"] == 1
    assert counts["judge_calls"] == 1
    assert [(state, reason) for _, state, _, reason in world.ledger()] == [("failed", "deadline")]
    # A later record the deadline cuts is not counted: the time went to the first.
    times = iter([0.0, 0.0, 1000.0])  # the start, one record, then the deadline
    counts = world.sweep(monotonic=lambda: next(times, 1000.0))
    assert counts["records_extracted"] == 1 and counts["deadline_reached"] == 1
    assert counts.get("records_failed", 0) == 0


def test_a_record_the_deadline_cuts_before_its_first_call_has_not_started(
    world: World,
) -> None:
    """D2-1: a deadline shorter than one judge call no longer loops a poisoned record uncounted.

    The reviewer's harness: the first record's one call fails per call after
    60 s, past the 30 s deadline; the healthy record behind it is cut before it
    makes any call. That record has not started, so the pass started exactly
    one record and the poisoned record's held failure is counted.
    """
    world.series()
    world.model.poison = ("Week 4 notes",)  # the newest occurrence's notes: first in order
    clock = [0.0]
    answer = world.model.judge

    def slow(request: JudgeRequest) -> JudgeResult:
        clock[0] += 60.0  # one call outlasts the whole pass
        return answer(request)

    world.model.judge = slow  # type: ignore[method-assign]
    counts = world.sweep(max_seconds=30.0, monotonic=lambda: clock[0])
    assert counts["judge_calls"] == 1 and counts["deadline_reached"] == 1
    assert counts.get("failures_uncounted", 0) == 0
    assert counts.get("failed_deadline", 0) == 0  # the cut record is not charged
    # Counted (attempts 1), so the next pass tries the untried records first.
    assert [(state, n, reason) for _, state, n, reason in world.ledger()] == [
        ("failed", 1, "model_call_failed")
    ]


def test_a_record_larger_than_the_allowance_is_skipped_and_never_overruns_it(
    world: World,
) -> None:
    """S-2: the first record of a pass is held to the allowance too."""
    upcoming, prior = world.series()
    _replace_notes(world, prior[3], _long_notes(4))  # four chunks, first in order
    counts = world.sweep(max_calls=3)
    assert counts["judge_calls"] <= 3, counts  # never above the allowance
    assert counts["judge_calls"] == 3 and counts["record_exceeds_allowance"] == 1
    assert counts["records_extracted"] == 3
    # An allowance that fits it extracts it, all four chunks in one pass.
    counts = world.sweep(max_calls=10)
    assert counts.get("record_exceeds_allowance", 0) == 0
    assert counts["records_extracted"] == 3 and counts["judge_calls"] == 4 + 2
    carry = world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"]
    assert carry["extraction_state"] == "complete"


def test_a_new_extractor_version_extracts_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N-5: the extractor version is part of the ledger key."""
    upcoming, _ = world.series()
    world.sweep()
    import my_pa.application.meeting_prep as planner
    import my_pa.application.prep_extraction as step

    monkeypatch.setattr(planner, "EXTRACTOR_VERSION", "prep_extractor_v2")
    monkeypatch.setattr(step, "EXTRACTOR_VERSION", "prep_extractor_v2")
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["carry_forward"][
        "extraction_state"
    ] == ("pending")
    assert world.sweep()["records_extracted"] == 6
    assert world.count(prep_extractions) == 12


def test_the_budget_and_the_daytime_rule_bound_a_pass(world: World) -> None:
    world.series()
    assert world.sweep(max_calls=2)["judge_calls"] == 2
    # 21:00 New York is off-hours; a window that excludes it is daytime, and
    # daytime serves only Meetings within 24 hours (the upcoming one is 4 days out).
    counts = world.sweep(window=(time(1), time(2)))
    assert counts["daytime"] == 1 and counts.get("judge_calls", 0) == 0
    assert world.sweep(window=(time(1), time(2)), daytime_max_calls=0)["skipped_no_budget"] == 1
    world.model.up = False
    assert world.sweep()["skipped_unavailable"] == 1


def test_a_pass_with_nothing_pending_never_touches_the_model(world: World) -> None:
    """No pending record: no judge call and no probe (owner, 2026-12-21: no useless loads)."""
    world.model.up = False
    counts = world.sweep()
    assert counts.get("records_pending", 0) == 0
    assert "skipped_unavailable" not in counts
    assert (world.model.probes, world.model.judgements) == (0, [])


def test_meetings_context_read_is_byte_identical_around_planning(world: World) -> None:
    upcoming, _ = world.series()

    def context() -> str:
        return _canonical(world.ok("meetings.context.read", {"meeting_ids": [upcoming]}))

    before = context()
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    world.ok("prep.plan.refine", {"plan_id": plan["plan_id"], "terms": ["crane"]})
    world.sweep()
    assert context() == before


def test_another_principal_reaches_no_plan_and_no_run(world: World) -> None:
    """Partition isolation."""
    upcoming, prior = world.series()
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    world.ok("prep.run.submit", _submission(upcoming, prior))
    theirs = world.theirs

    assert world.refused("prep.plan.read", {"meeting_id": upcoming}, principal_id=theirs) == (
        "not_found",
        ["meeting_id"],
    )
    assert world.refused(
        "prep.plan.refine", {"plan_id": plan["plan_id"], "terms": ["x"]}, principal_id=theirs
    ) == ("not_found", ["plan_id"])
    assert world.refused("prep.run.read", {"meeting_id": upcoming}, principal_id=theirs) == (
        "not_found",
        ["meeting_id"],
    )
    their_meeting = str(world.meeting(UPCOMING_START, principal_id=theirs)["meeting_id"])
    plan_of_theirs = world.ok("prep.plan.read", {"meeting_id": their_meeting}, principal_id=theirs)
    assert plan_of_theirs["history_basis"]["occurrences"] == []
    assert plan_of_theirs["plan_id"] != plan["plan_id"]


def test_excerpts_are_withheld_without_the_record_read_grant(world: World) -> None:
    """Q1: note and transcript text only under the caller's own `meetings.record.read`."""
    upcoming, _ = world.series()

    granted = world.ok("prep.plan.read", {"meeting_id": upcoming}, client=CLAUDE_CLIENT)
    history = granted["history_basis"]
    assert history["excerpts"] == "included"
    assert history["occurrences"][0]["notes"]["excerpt"]["text"] == _notes(4)

    withheld = world.ok(
        "prep.plan.read",
        {"meeting_id": upcoming},
        client=CLAUDE_CLIENT,
        withhold=("meetings.record.read",),
    )
    history = withheld["history_basis"]
    assert history["excerpts"] == "withheld_no_grant"
    for occurrence in history["occurrences"]:
        assert occurrence["notes"]["excerpt"] is None
        assert occurrence["transcript"]["excerpt"] is None
        assert occurrence["notes"]["note_version_id"]  # which records exist is still said
    assert _notes(4) not in _canonical(withheld)
    # A local caller (no grant set) holds every served read.
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["history_basis"]["excerpts"] == (
        "included"
    )


def test_the_semantic_scan_runs_without_the_meeting_row_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q4: another transaction can lock the Meeting while the plan's search runs."""
    from my_pa.application.meeting_prep import PrepPlanner

    upcoming, _ = world.series()
    seed_task(world.engine, world.mine, "Synthetic crane pad", "pending decision")
    sweeper(world.engine, world.model).sweep(world.mine)
    original = PrepPlanner._semantic
    probes: list[bool] = []

    def probing(self: PrepPlanner, *args: Any, **kwargs: Any) -> dict[str, object]:  # noqa: ANN401
        with world.audit_engine.connect() as other:
            other.execute(text("SET LOCAL lock_timeout = '1s'"))
            try:
                other.execute(
                    text(
                        "SELECT 1 FROM knowledge.meetings WHERE meeting_id = :m FOR UPDATE NOWAIT"
                    ),
                    {"m": upcoming},
                )
                probes.append(True)
            except DBAPIError:
                probes.append(False)
            other.rollback()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PrepPlanner, "_semantic", probing)
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    assert plan["myp_searches"]["semantic"]["state"] == "searched"
    assert probes == [True]  # one search, and the row was free during it


def test_a_change_between_the_search_and_the_lock_is_in_the_stored_version(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q4: inputs are read again under the lock; changed topics are searched again."""
    from my_pa.application.meeting_prep import PrepPlanner

    upcoming, prior = world.series()
    original = PrepPlanner._semantic
    calls: list[int] = []

    def racing(self: PrepPlanner, topics: Any, **kwargs: Any) -> dict[str, object]:  # noqa: ANN401
        calls.append(len(topics))
        if len(calls) == 1:  # a concurrent `meetings.update` lands mid-search
            _replace_notes(world, prior[3], _notes(4) + "\n\nRFI 777 raised today.")
        return original(self, topics, **kwargs)

    monkeypatch.setattr(PrepPlanner, "_semantic", racing)
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    identifiers = {entry["identifier"] for entry in plan["carry_forward"]["identifiers"]}
    assert "rfi:777" in identifiers  # the stored version reflects the locked re-read
    assert len(calls) == 2  # the moved topics were searched again


def test_two_interleaved_refines_keep_each_others_terms(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-2: a refine merges its terms onto the newest version's, read under the lock."""
    from my_pa.application.meeting_prep import PrepPlanner

    upcoming, _ = world.series()
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    cited = world.ok("prep.plan.refine", {"plan_id": plan["plan_id"], "terms": ["tower crane"]})
    original = PrepPlanner._semantic
    calls: list[int] = []

    def racing(self: PrepPlanner, topics: Any, **kwargs: Any) -> dict[str, object]:  # noqa: ANN401
        calls.append(len(topics))
        if len(calls) == 1:  # refine B commits while refine A is still searching
            world.ok("prep.plan.refine", {"plan_id": plan["plan_id"], "terms": ["RFI 174"]})
        return original(self, topics, **kwargs)

    monkeypatch.setattr(PrepPlanner, "_semantic", racing)
    refined = world.ok("prep.plan.refine", {"plan_id": plan["plan_id"], "terms": ["slab pour"]})
    assert cited["version"] == 2 and refined["version"] == 4  # B was version 3
    assert refined["refine_terms"] == ["tower crane", "RFI 174", "slab pour"]
    monkeypatch.undo()
    assert world.ok("prep.plan.read", {"meeting_id": upcoming})["refine_terms"] == [
        "tower crane",
        "RFI 174",
        "slab pour",
    ]


def test_the_plan_reports_the_totals_of_its_capped_lists(world: World) -> None:
    """S-3 on a real plan: every capped list carries its total and whether it was cut."""
    upcoming, prior = world.series()
    many = " ".join(f"RFI {n}" for n in range(500, 545))
    _replace_notes(world, prior[3], _notes(4) + "\n\n" + many)
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    carry = plan["carry_forward"]
    assert len(carry["identifiers"]) == 30 and carry["identifiers_truncated"] is True
    assert carry["identifiers_total"] > 45
    assert (carry["extracted_total"], carry["extracted_truncated"]) == (0, False)
    semantic = plan["myp_searches"]["semantic"]
    assert semantic["topics_total"] == len(plan["topics"])
    assert semantic["topics_truncated"] is (len(plan["topics"]) > 8)
    keyword = plan["myp_searches"]["keyword"]
    assert keyword["identifiers_truncated"] is (keyword["identifiers_total"] > 6)
    assert all("messages_truncated" in result for result in keyword["results"])


# ============================================================== WP2: prep runs


def _submission(meeting_id: str, prior: list[str], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    payload: dict[str, Any] = {
        "meeting_id": meeting_id,
        "items": [
            {
                "kind": "rfi",
                "title": "RFI 174 answer due Friday",
                "rationale": "Open at the last occurrence.",
                "expected_discussion": True,
                "evidence": [
                    {"kind": "meeting", "record_id": prior[-1]},
                    {
                        "kind": "sharepoint",
                        "url": "https://example.sharepoint.com/sites/p/RFI-174.pdf",
                        "drive_item_id": "01SYNTHETIC",
                        "title": "RFI 174",
                        "last_modified": "2026-11-30T12:00:00Z",
                        "query_id": "spq_0123456789ab",
                    },
                ],
            },
            {"kind": "decision_pending", "title": "Crane pad", "expected_discussion": False},
        ],
    }
    payload.update(extra)
    return payload


def test_a_submitted_run_is_stored_rendered_and_becomes_the_prep(world: World) -> None:
    """AC2.1, with the platform and writer derived from the authenticated client."""
    upcoming, prior = world.series()
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    payload = _submission(upcoming, prior, plan_id=plan["plan_id"], plan_version=plan["version"])

    answer = world.ok("prep.run.submit", payload, client=CLAUDE_CLIENT)

    assert answer["outcome"] == "created"
    run = answer["run"]
    assert run["prep_platform"] == "claude"
    assert run["writer_ref"] == client_ref_of(
        derive_creator(CreatorKind.REMOTE_CLIENT, CLAUDE_CLIENT)
    )
    assert (run["plan_id"], run["plan_version"]) == (plan["plan_id"], 1)
    assert run["rules"] == {"item_rule": "prep_items_v1", "render_rule": "prep_render_v3"}
    assert run["brief_sha256"] is None
    assert [item["kind"] for item in run["items"]] == ["rfi", "decision_pending"]
    sharepoint = run["items"][0]["evidence"][1]
    assert sharepoint["url"].endswith("RFI-174.pdf") and sharepoint["query_id"].startswith("spq_")
    expected = render_prep_markdown(
        PrepRunRequest.build(
            meeting_id=upcoming,
            plan_id=plan["plan_id"],
            plan_version=1,
            items=payload["items"],
        ),
        # WP-CITE (v3): each evidence record is rendered as its citation, the
        # same one `records.cite` answers for it.
        citations=_cited(world, payload["items"]),
    )
    assert world.prep_digest(upcoming) == hashlib.sha256(expected.encode()).hexdigest()
    assert run["run_id"] not in expected and plan["plan_id"] not in expected
    read = world.ok("prep.run.read", {"meeting_id": upcoming})
    assert read["current_prep"]["gradability"] == "gradable"
    assert read["current_prep"]["run_id"] == run["run_id"]
    assert read["runs"][0]["run_id"] == run["run_id"]


_CITED: Final = ("citation", "citation_tag", "body_for_reading", "brief_for_reading")


def _uncited(value: Any) -> Any:  # noqa: ANN401 - a JSON value
    """`value` without the keys of a citation that a read answer adds."""
    if isinstance(value, dict):
        return {key: _uncited(child) for key, child in value.items() if key not in _CITED}
    if isinstance(value, list):
        return [_uncited(child) for child in value]
    return value


def _cited(world: World, items: list[dict[str, Any]]) -> dict[str, str]:
    """Each evidence record's citation, as `records.cite` answers it."""
    record_ids = sorted(
        {
            str(evidence["record_id"])
            for item in items
            for evidence in item.get("evidence", ())
            if "record_id" in evidence
        }
    )
    answer = world.ok("records.cite", {"record_ids": record_ids})
    return {
        entry["record_id"]: entry["citation_tag"]
        for entry in answer["citations"]
        if entry["status"] == "cited"
    }


def test_a_payload_platform_is_ignored_and_unmapped_or_local_callers_are_named(
    world: World,
) -> None:
    upcoming, prior = world.series()
    claimed = world.ok(
        "prep.run.submit",
        _submission(upcoming, prior, prep_platform="chatgpt", writer_ref="forged"),
        client=CLAUDE_CLIENT,
    )["run"]
    assert claimed["prep_platform"] == "claude"
    assert claimed["writer_ref"] != "forged"

    other = world.ok(
        "prep.run.submit",
        _submission(upcoming, prior[:-1]),
        client=OTHER_CLIENT,
    )["run"]
    assert other["prep_platform"] == "other"
    local = world.ok("prep.run.submit", _submission(upcoming, prior[:-2]))["run"]
    assert local["prep_platform"] == "local"
    assert local["writer_ref"].startswith("local_principal:")


def test_the_same_manifest_again_is_replayed_with_no_second_prep(world: World) -> None:
    """AC2.2: idempotent by content, with no idempotency key."""
    upcoming, prior = world.series()
    first = world.ok("prep.run.submit", _submission(upcoming, prior))
    versions = world.count(meeting_prep_versions)

    again = world.ok("prep.run.submit", _submission(upcoming, prior))

    assert again["outcome"] == "replayed"
    assert again["run"] == first["run"]
    assert world.count(prep_runs) == 1 and world.count(prep_items) == 2
    assert world.count(meeting_prep_versions) == versions


BRIEF = (
    "# Purpose\n\nAgree the crane pad.\n\n## Waiting on others\n\n- RFI 174 [1]\n\n"
    "## Sources\n\n[1] RFI 174\n"
)


def test_a_brief_is_the_prep_verbatim_with_its_footer_and_the_items_stay_on_the_run(
    world: World,
) -> None:
    """`prep_render_v3`: the stored prep is the brief and one footer line; still gradable."""
    upcoming, prior = world.series()
    answer = world.ok("prep.run.submit", _submission(upcoming, prior, brief_markdown=BRIEF))

    run = answer["run"]
    assert answer["outcome"] == "created"
    assert run["brief_sha256"] == hashlib.sha256(BRIEF.encode()).hexdigest()
    assert [item["title"] for item in run["items"]] == ["RFI 174 answer due Friday", "Crane pad"]
    stored = f"{BRIEF}\n\n_Prep run: 2 items, 1 expected to be discussed (prep_render_v3)._"
    assert world.prep_digest(upcoming) == hashlib.sha256(stored.encode()).hexdigest()
    with world.engine.connect() as connection:
        held = connection.execute(select(prep_runs.c.brief_sha256)).scalar_one()
    assert held == run["brief_sha256"]
    read = world.ok("prep.run.read", {"meeting_id": upcoming})
    assert read["current_prep"]["gradability"] == "gradable"
    # WP-CITE: the read cites each evidence record; the write's answer does not.
    assert _uncited(read["runs"][0]["items"]) == run["items"]


def test_the_notebook_worker_reads_a_coded_brief_with_the_digest_its_run_kept(
    world: World,
) -> None:
    """MPI-NCS 1.0: the notebook is laid out from the exact brief the run sent."""
    upcoming, prior = world.series()
    coded = (Path(__file__).parents[1] / "fixtures/notebook_codes/harbor_standup.md").read_text()
    world.ok("prep.run.submit", _submission(upcoming, prior, brief_markdown=coded))

    def read() -> NotebookMeetingInput:
        with ingest_unit_of_work(world.engine)() as unit:
            row = unit.meeting_notebooks.meeting_input(world.mine, upcoming)
        assert row is not None
        return row

    row = read()
    assert row.prep_brief_sha256 == hashlib.sha256(coded.encode()).hexdigest()
    assert row.prep_markdown is not None and row.prep_markdown != coded
    layout = build_coded_notebook(
        NotebookMeeting(row.meeting_id, row.title, row.start_at, row.end_at, row.timezone_name),
        row.prep_markdown,
        notebook_pdf().measure,
        brief_sha256=row.prep_brief_sha256,
    )
    assert layout.pages[0].kind == "topics" and len(layout.section_pages) == 9
    # The head decides: a later run without a brief has no digest.
    world.ok("prep.run.submit", _submission(upcoming, prior))
    assert read().prep_brief_sha256 is None


def test_the_same_items_with_another_brief_are_a_new_run_and_the_same_pair_replays(
    world: World,
) -> None:
    upcoming, prior = world.series()
    first = world.ok("prep.run.submit", _submission(upcoming, prior, brief_markdown=BRIEF))
    replay = world.ok("prep.run.submit", _submission(upcoming, prior, brief_markdown=BRIEF))
    other = world.ok(
        "prep.run.submit", _submission(upcoming, prior, brief_markdown=BRIEF + "\nMore.")
    )
    plain = world.ok("prep.run.submit", _submission(upcoming, prior))

    assert replay["outcome"] == "replayed" and replay["run"] == first["run"]
    assert other["outcome"] == "created" and plain["outcome"] == "created"
    assert len({first["run"]["run_id"], other["run"]["run_id"], plain["run"]["run_id"]}) == 3
    assert world.count(prep_runs) == 3


def test_an_overlong_or_blank_brief_is_refused_and_nothing_is_stored(world: World) -> None:
    upcoming, prior = world.series()
    for brief in ("y" * (MAX_BRIEF_CHARACTERS + 1), " \n "):
        assert world.refused(
            "prep.run.submit", _submission(upcoming, prior, brief_markdown=brief)
        ) == ("invalid_request", ["brief_markdown"])
    assert world.count(prep_runs) == 0


def test_a_brief_and_its_footer_over_the_prep_limit_are_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The combined check, reached by lowering the prep limit the submit path reads."""
    upcoming, prior = world.series()
    monkeypatch.setattr(meeting_prep_module, "MAX_MEETING_PREP_CHARACTERS", len(BRIEF) + 10)
    assert world.refused("prep.run.submit", _submission(upcoming, prior, brief_markdown=BRIEF)) == (
        "invalid_request",
        ["brief_markdown"],
    )
    assert world.count(prep_runs) == 0


@pytest.mark.parametrize("foreign", [True, False])
def test_a_foreign_or_absent_evidence_id_is_refused_and_nothing_is_stored(
    world: World, foreign: bool
) -> None:
    """AC2.2: evidence validated in the caller's own partition."""
    upcoming, prior = world.series()
    other = (
        str(world.meeting(UPCOMING_START, principal_id=world.theirs)["meeting_id"])
        if foreign
        else issue_identifier(IdKind.MEETING)
    )
    payload = _submission(upcoming, [*prior[:-1], other])

    assert world.refused("prep.run.submit", payload) == ("not_found", ["evidence_id"])
    assert world.count(prep_runs) == 0
    assert world.prep_digest(upcoming) is None


def test_a_cited_plan_must_be_this_meetings_version(world: World) -> None:
    upcoming, prior = world.series()
    plan = world.ok("prep.plan.read", {"meeting_id": upcoming})
    wrong = _submission(upcoming, prior, plan_id=plan["plan_id"], plan_version=7)
    assert world.refused("prep.run.submit", wrong) == ("not_found", ["plan_id"])
    half = _submission(upcoming, prior, plan_id=plan["plan_id"])
    assert world.refused("prep.run.submit", half) == ("invalid_request", ["plan_version"])


def test_a_legacy_prep_still_works_and_reads_ungradable(world: World) -> None:
    """AC2.3."""
    upcoming, prior = world.series()
    version = world.ok("meetings.read", {"meeting_id": upcoming})["meeting"]["version"]
    world.ok(
        "meetings.update",
        {
            "meeting_id": upcoming,
            "expected_version": version,
            "idempotency_key": issue_identifier(IdKind.CORRELATION),
            "prep_markdown": "# Hand-written prep",
        },
    )
    read = world.ok("prep.run.read", {"meeting_id": upcoming})
    assert read["current_prep"]["gradability"] == "ungradable"
    assert read["runs"] == []

    world.ok("prep.run.submit", _submission(upcoming, prior))
    assert world.ok("prep.run.read", {"meeting_id": upcoming})["current_prep"]["gradability"] == (
        "gradable"
    )


def test_refused_payloads_name_their_field(world: World) -> None:
    upcoming, prior = world.series()
    cases: list[tuple[dict[str, Any], str]] = [
        ({**_submission(upcoming, prior), "items": []}, "items"),
        (
            {**_submission(upcoming, prior), "items": [{"kind": "gossip", "title": "x"}]},
            "item_kind",
        ),
        (
            {
                **_submission(upcoming, prior),
                "items": [
                    {
                        "kind": "topic",
                        "title": "x",
                        "evidence": [{"kind": "sharepoint", "url": "http://insecure"}],
                    }
                ],
            },
            "sharepoint_url",
        ),
        (
            {
                **_submission(upcoming, prior),
                "items": [
                    {
                        "kind": "topic",
                        "title": "x",
                        "evidence": [{"kind": "meeting", "record_id": "x"}],
                    }
                ],
            },
            "evidence_id",
        ),
    ]
    for payload, detail in cases:
        assert world.refused("prep.run.submit", payload) == ("invalid_request", [detail])
    assert world.count(prep_runs) == 0


def test_runs_plans_and_items_are_append_only(world: World) -> None:
    upcoming, prior = world.series()
    world.ok("prep.plan.read", {"meeting_id": upcoming})
    world.ok("prep.run.submit", _submission(upcoming, prior))
    for table in ("prep_runs", "prep_items", "prep_plans"):
        for statement in (
            f"UPDATE knowledge.{table} SET created_at = created_at",  # noqa: S608
            f"DELETE FROM knowledge.{table}",  # noqa: S608
            f"TRUNCATE knowledge.{table} CASCADE",
        ):
            if table == "prep_items" and "created_at" in statement:
                statement = statement.replace("created_at = created_at", "ordinal = ordinal")
            with pytest.raises(DBAPIError, match="refuses"), world.engine.begin() as connection:
                connection.execute(text(statement))


def _prep_markdown(world: World, meeting_id: str) -> str:
    with world.engine.connect() as connection:
        return str(
            connection.execute(
                select(meeting_prep_versions.c.content_markdown)
                .where(meeting_prep_versions.c.meeting_id == meeting_id)
                .order_by(meeting_prep_versions.c.version_number.desc())
                .limit(1)
            ).scalar_one()
        )


def test_evidence_is_cited_only_under_the_submitters_own_grants(world: World) -> None:
    """WP-CITE corrective cycle 1 (M2): an email the client may not read stays uncited.

    Its subject and sender reach the prep only when the submitting client holds
    `communications.read`; without it the message is named by its kind alone.
    """
    upcoming, _prior = world.series()
    other = str(world.meeting("2026-12-11T15:00:00Z", title="Synthetic other")["meeting_id"])
    subject = "Synthetic curtain wall submittal"
    mail = MailWorld(world.engine, principal_id=world.mine, tag="prepcite").message(
        1,
        subject=subject,
        text="Synthetic body.",
        when=datetime(2026, 12, 3, 15, 45, tzinfo=UTC),
        participants=(("from", "sender@example.invalid"),),
    )

    def submission(meeting_id: str) -> dict[str, Any]:
        return {
            "meeting_id": meeting_id,
            "items": [
                {
                    "kind": "rfi",
                    "title": "Submittal review",
                    "expected_discussion": True,
                    "evidence": [{"kind": "communication_message", "record_id": mail}],
                }
            ],
        }

    world.ok(
        "prep.run.submit",
        submission(upcoming),
        client=CLAUDE_CLIENT,
        withhold=("communications.read", "communications.search"),
    )
    restricted = _prep_markdown(world, upcoming)
    assert subject not in restricted and mail not in restricted

    world.ok("prep.run.submit", submission(other), client=CLAUDE_CLIENT)
    allowed = _prep_markdown(world, other)
    assert f"[{mail} | Email from " in allowed and f" with subject {subject}]" in allowed
