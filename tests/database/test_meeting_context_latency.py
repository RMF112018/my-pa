"""WP5-C (WP5-R1 F-1): the latency guard of `meetings.context.read` on the WP4 latency seed.

The `database` tier. The WP4 latency set (`test_communications_search_latency._seed`:
3,500 messages, 28,000 participant rows, every message inside a 14-day window)
is bulk-written under a real Meeting partition, then batches of 1 and 10
Meetings are read end to end through `MeetingContextReads` (unit of work, every
statement, the Python assembly) at the defaults (14 days, 15 per Meeting) and
at the maximum (90 days, 50 per Meeting).

Every Meeting asks with every criterion, in the dense shape: 8 attendees, three
identifiers, a Project number that occurs in the corpus, and (WP-RANK C1 F2,
title-terms rule v2) a title of one distinctive word (`bollard`, appended to
every 70th message's text: 50 of 3,500, 1.4%), one common word (an attendee
name of the seed, about 17%) and one ubiquitous word (`inspection`, never
asked), so the title branch runs with strong and weak matches.

WP5-S4 adds the `pulse` shape: the synthetic project-report world
(`build_world` and `extend_world`, through the real WP3P path) under the same
Principal, and 10 more Meetings of the same shape spread over its 3 available
Projects (each given a Project number that occurs in the corpus, since a number
is unique per Principal), read at the defaults with
`MY_PA_PROJECT_REPORTS_ENABLED` on, as a batch of 10 and of 1 (WP5-S6: every
shape is measured with PULSE off and on).

WP-MCS: every shape is measured again once the mail status projection is
computed (`restatus`), so the state row and the status join over every matched
conversation run (`*_status`); and on this seed, the candidate statement is
proved to answer, row for row and in order, what the pre-WP-MCS statement
answers for every batch the shapes ask (`assert_selection_unchanged`).

The p50 and p95 over `RUNS` runs are recorded (`record_property`, printed under
`-s`). The assertion is the loose test ceiling of ruling D15 (3 s at p95); the
D15 budget itself is evidence, and the Manager's real-corpus run its authority.
Every value is synthetic.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Callable
from datetime import timedelta
from math import ceil
from typing import Final

import pytest
from sqlalchemy import update

from my_pa.application.commands import CreateMeeting
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.meeting_context import (
    MeetingContextReads,
    MeetingContextRequest,
    PulseState,
)
from my_pa.bootstrap.project_reports import project_reports_unit_of_work
from my_pa.contracts.ports import MeetingContextCandidateQuery
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from my_pa.infrastructure.persistence.tables import communication_messages, projects
from tests.contract.test_meeting_mcp import _insert_partition
from tests.database.communications_search_world import NOW, unit_of_work
from tests.database.test_communications_search_latency import _seed
from tests.database.test_meeting_context_status import assert_selection_unchanged
from tests.database.test_task_record_events import Runtime
from tests.unit.project_report_reads_scene import (
    OBS_PROJECT,
    RFI_PROJECT,
    ReadsScene,
    build_world,
    database_scene,
)
from tests.unit.project_reports_reads_service_cases import PAIR_PROJECT, extend_world

pytestmark = pytest.mark.database

RUNS: Final = 20
CEILING_SECONDS: Final = 3.0
#: A synthetic Project number that occurs in the seed's text (`RFI 174`).
NUMBER: Final = "174"
#: The 3 project-report Projects' numbers: unique per Principal, each in the seed (a subject).
PULSE_NUMBERS: Final = ("175", "176", "177")
#: WP-RANK C1 F2: every this-many-th seed message holds the titles' distinctive word.
DISTINCTIVE_EVERY: Final = 70
#: The seed's attendee names (`_NAMES`) that are not stop words: each in about 17%.
_COMMON_NAMES: Final = ("Ana", "Kim", "Lee", "Bob")


def _timed(call: Callable[[], object]) -> tuple[float, float]:
    call()  # warm the plan and the cache
    samples = []
    for _ in range(RUNS):
        start = time.perf_counter()
        call()
        samples.append(time.perf_counter() - start)
    samples.sort()
    return statistics.median(samples), samples[ceil(0.95 * len(samples)) - 1]


def test_the_context_latency_on_the_wp4_seed(
    disposable_database: str,
    record_property: Callable[[str, object], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = Runtime(disposable_database)
    try:
        with runtime.work_engine.begin() as connection:
            partition = _insert_partition(connection)
            connection.execute(
                update(projects)
                .where(projects.c.project_id == partition.project_id)
                .values(project_number=NUMBER)
            )
        principal_id = partition.principal.principal_id
        _seed(runtime.work_engine, principal_id)
        # WP-RANK C1 F2: one distinctive word for the titles (1.4% of the seed).
        with runtime.work_engine.begin() as connection:
            connection.execute(
                update(communication_messages)
                .where(
                    communication_messages.c.principal_id == principal_id,
                    communication_messages.c.text_record_ordinal % DISTINCTIVE_EVERY == 0,
                )
                .values(search_text=communication_messages.c.search_text + " bollard")
            )
        with runtime.work_engine.begin() as connection:
            for table in ("messages", "participants", "identifiers", "observations"):
                connection.exec_driver_sql(f"ANALYZE knowledge.communication_{table}")
        # The project-report world under the same Principal (WP5-S4).
        reports = ReadsScene(
            unit=project_reports_unit_of_work(runtime.work_engine),
            add_project=database_scene(runtime.work_engine).add_project,
            principal_id=principal_id,
        )
        build_world(reports)
        extend_world(reports)
        pulse_projects = [RFI_PROJECT[1], OBS_PROJECT[1], PAIR_PROJECT[1]]
        with runtime.work_engine.begin() as connection:
            for project_id, number in zip(pulse_projects, PULSE_NUMBERS, strict=True):
                connection.execute(
                    update(projects)
                    .where(projects.c.project_id == project_id)
                    .values(project_number=number)
                )

        def meeting(k: int, key: str, project_id: str) -> str:
            created = runtime.ok(
                CreateMeeting(
                    title=f"Bollard {_COMMON_NAMES[k % len(_COMMON_NAMES)]} inspection {k}",
                    start_at=NOW - timedelta(hours=3),
                    timezone_name="UTC",
                    idempotency_key=f"{key}-{k}",
                    attendees=tuple(
                        {"email": f"person{(k * 13 + j) % 600}@example.invalid"} for j in range(8)
                    ),
                    description=f"RFI {k * 7}, RFI {k * 7 + 1} and CO 3",
                    project_id=project_id,
                ),
                principal_id=principal_id,
            )
            return str(created["meeting"]["meeting_id"])

        ids = [meeting(k, "latency", partition.project_id) for k in range(10)]
        linked = [meeting(k, "pulse", pulse_projects[k % 3]) for k in range(10)]
        service = MeetingContextReads(
            unit_of_work=unit_of_work(runtime.work_engine), clock=lambda: NOW
        )

        def read(count: int, **bounds: int) -> Callable[[], object]:
            request = MeetingContextRequest(meeting_ids=ids[:count], **bounds)
            return lambda: service.read(principal_id, request)

        answer = service.read(principal_id, MeetingContextRequest(meeting_ids=ids))
        sections = [context.communications for context in answer.meetings]
        assert all(section.matched_total > 15 for section in sections)
        assert all(section.inputs.project_number.value == "used" for section in sections)
        # WP-RANK C1 F2: the title branch runs, distinctive + common, the ubiquitous word unasked.
        classes = {
            (c.distinctive, c.common, c.ubiquitous, c.absent)
            for c in (section.inputs.title_term_classes for section in sections)
        }
        assert classes == {(1, 1, 1, 0)}, classes
        matches = {m.title_match.value for section in sections for m in section.messages}
        assert "strong" in matches, matches
        # The Project number occurs in the corpus: its branch returns rows, not only asks.
        assert any(
            "project_number" in [r.value for r in m.matched_by]
            for section in sections
            for m in section.messages
        )
        pulse_service = MeetingContextReads(
            unit_of_work=unit_of_work(runtime.work_engine),
            clock=lambda: NOW,
            project_reports_enabled=True,
        )
        pulse_request = MeetingContextRequest(meeting_ids=linked)
        pulse_one = MeetingContextRequest(meeting_ids=linked[:1])
        pulsed = pulse_service.read(principal_id, pulse_request)
        assert {context.pulse.state for context in pulsed.meetings} == {PulseState.AVAILABLE}
        assert any(context.pulse.rfis for context in pulsed.meetings)
        shapes: dict[str, Callable[[], object]] = {
            "context_1_defaults": read(1),
            "context_10_defaults": read(10),
            "context_1_maximum": read(1, lookback_days=90, per_meeting_limit=50),
            "context_10_maximum": read(10, lookback_days=90, per_meeting_limit=50),
            "context_1_defaults_pulse": lambda: pulse_service.read(principal_id, pulse_one),
            "context_10_defaults_pulse_3_projects": lambda: pulse_service.read(
                principal_id, pulse_request
            ),
        }
        figures = {}
        for name, call in shapes.items():
            p50, p95 = _timed(call)
            figures[name] = (round(p50 * 1000, 1), round(p95 * 1000, 1))
            record_property(name, f"p50={p50 * 1000:.1f}ms p95={p95 * 1000:.1f}ms")
        # WP-MCS: the same shapes with the status projection computed.
        CommunicationsRestatus(unit_of_work=unit_of_work(runtime.work_engine)).restatus(
            principal_id
        )
        with runtime.work_engine.begin() as connection:
            for table in ("status_messages", "status_conversations"):
                connection.exec_driver_sql(f"ANALYZE knowledge.communication_{table}")
        computed = service.read(principal_id, MeetingContextRequest(meeting_ids=ids))
        assert computed.status_state.state == "ready"
        summaries = [context.communications.status_summary for context in computed.meetings]
        assert all(
            s is not None and s.conversations_total == c.communications.matched_total
            for s, c in zip(summaries, computed.meetings, strict=True)
        )
        for name, call in list(shapes.items()):
            p50, p95 = _timed(call)
            figures[f"{name}_status"] = (round(p50 * 1000, 1), round(p95 * 1000, 1))
            record_property(f"{name}_status", f"p50={p50 * 1000:.1f}ms p95={p95 * 1000:.1f}ms")
        # Ranking and selection unchanged on the seed: every batch the shapes asked.
        asked: list[MeetingContextCandidateQuery] = []
        original = SqlCommunicationsRepository.context_candidates

        def recording(
            self: SqlCommunicationsRepository, principal: str, query: MeetingContextCandidateQuery
        ) -> object:
            asked.append(query)
            return original(self, principal, query)

        monkeypatch.setattr(SqlCommunicationsRepository, "context_candidates", recording)
        for call in shapes.values():
            call()
        monkeypatch.undo()
        assert len(asked) == len(shapes)
        compared = sum(
            assert_selection_unchanged(runtime.work_engine, principal_id, query) for query in asked
        )
        assert compared > 100
        print(f"\ncontext latency (ms, p50/p95) over {RUNS} runs:")
        for name, (p50, p95) in figures.items():
            print(f"  {name}: {p50} / {p95}")
        assert all(p95 / 1000 < CEILING_SECONDS for _, p95 in figures.values()), figures
    finally:
        runtime.close()
