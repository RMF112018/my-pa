"""MPI-DDEP 07, service capability D: the whole local loop with the daily lane beside it.

A fictional calendar entry goes through the plane's own steps to a prep, a notebook and its
receipt; then a refresh that finds nothing, or something. Each phase is a new process. The daily
report's step (`apps.worker.report_notebooks_step`) runs in a thread of its own the whole time,
over the same database and the same notebook lock, with its own fixtures and its own fake cloud.

`measured` prints what was **observed** (seconds of this machine, for each step) apart from what
is **planned** (the invented clock against the policy's deadlines). The second is no measurement:
research, a real cloud and a tablet take time that nothing here knows. Run with `-s` to see it.
"""

from __future__ import annotations

import json
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from apps import worker
from sqlalchemy import text

from my_pa.domain.common.time import ensure_utc
from my_pa.domain.meeting.notebook_edition import EditionState
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from tests.database.test_meeting_application import _partition
from tests.database.test_prep_notebook_service import rows
from tests.database.test_prep_service import native, newer, written
from tests.database.test_prep_watch import dog
from tests.database.test_report_notebooks import FOLDER, World
from tests.ddep_joint.documents import plain
from tests.ddep_joint.invented import MINUTE, answer
from tests.ddep_joint.native import NativeService
from tests.meeting_notebook_fake_rmapi import FakeRmapi

pytestmark = pytest.mark.database


class Daily(threading.Thread):
    """The daily lane, in a process of its own as far as the locks are concerned."""

    def __init__(self, stage: NativeService, root: Path) -> None:
        super().__init__(daemon=True)
        (root / "workspace").mkdir(parents=True)
        (root / "cloud").mkdir()
        engine = stage.comp.engine
        with engine.begin() as link:
            mine = _partition(link).principal_id
        fake = FakeRmapi(root / "cloud", folders=("/TBR", FOLDER))
        creator = derive_creator(CreatorKind.LOCAL_PRINCIPAL, mine)
        self.world = World(engine, root / "workspace", fake, mine, creator)
        self.step = worker.report_notebooks_step(self.world.service(), mine)
        self.stop, self.turns, self.waited = threading.Event(), 0, 0
        self.failed: list[BaseException] = []

    def run(self) -> None:
        try:
            while not self.stop.is_set():
                with single_flight(self.world.engine, key=self.step.lock_key) as held:
                    if held:
                        assert self.step.run_once()
                        self.turns += 1
                    else:
                        self.waited += 1
                self.stop.wait(0.05)
        except BaseException as error:  # the test shows it
            self.failed.append(error)


@contextmanager
def measured(stage: NativeService, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The plane with a second user of the notebook lock, and the time that each step took."""
    took: dict[str, list[float]] = defaultdict(list)
    busy: dict[str, int] = defaultdict(int)

    def plane(*names: str) -> None:
        for step in stage.steps:
            if names and step.name not in names:
                continue
            for _ in range(2000):  # the next tick of the plane, without its minute
                with single_flight(stage.comp.engine, key=step.lock_key) as held:
                    if held:
                        began = time.perf_counter()
                        assert step.run_once()
                        took[step.name].append(time.perf_counter() - began)
                        break
                busy[step.name] += 1
                time.sleep(0.005)
            else:
                raise AssertionError(f"{step.name} never got its lock")

    monkeypatch.setattr(stage, "plane", plane)
    found: dict[str, Any] = {}
    yield found
    found["observed_seconds"] = {
        name: {"turns": len(all_), "median": round(sorted(all_)[len(all_) // 2], 4),
               "longest": round(max(all_), 3), "sum": round(sum(all_), 2)}
        for name, all_ in took.items()
    }  # fmt: skip
    found["turns_that_waited_for_the_lock"] = dict(busy)


def planned(stage: NativeService) -> dict[str, Any]:
    """By the invented clock: minutes before the start, against the policy."""
    start = stage.first.entry().start_at

    def before(at: Any) -> float | None:  # noqa: ANN401
        return None if at is None else round((start - ensure_utc(at)).total_seconds() / 60, 1)

    policy, found = stage.parts.dispatch.policy, {}
    for phase in (Phase.INITIAL, Phase.REFRESH):
        job, budget = stage.job(phase), policy.budget(phase)
        (run,) = stage.runs.of_job(job.job_id)
        editions = stage.comp.store.editions([stage.first.meeting_id])
        there = [e for e in editions if e.prep_version == job.prep_version]
        found[phase.value] = {
            "stages_minutes_before_start": {name: before(at) for name, at in run.passed},
            "claimed": before(job.claimed_at),
            "work_done": before(job.completed_at),
            "notebook_confirmed": before(there[0].confirmed_at) if there else None,
            "native_deadline": budget.native.total_seconds() / 60,
            "device_deadline": budget.device.total_seconds() / 60,
        }
    return found


@pytest.mark.parametrize("kind", ["material_delta", "verified_no_change"])
def test_a_fictional_day_beside_the_daily_lane(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    stage = native(cloned_database_url, tmp_path)
    daily = Daily(stage, tmp_path / "daily")
    began = time.perf_counter()
    with measured(stage, monkeypatch) as found:
        daily.start()
        run = stage.through(stage.first, lambda request: answer(stage.first, request), plain())
        assert (run.outcome, run.reasons) == ("verified", ())
        daily.world.day()  # the producer hands in while the other lane works
        restart = time.perf_counter()
        stage.new_process()
        found["restart_seconds"] = round(time.perf_counter() - restart, 3)
        material = kind == "material_delta"
        of = newer(stage, tmp_path) if material else unchanged(stage, tmp_path)

        def update(request: Any) -> dict[str, Any]:  # noqa: ANN401
            given = answer(of, request, kind, attempt="w2")
            if material:
                given["claims"][0]["assertion"] = "Gate B opens on January 25."
            return given

        run = stage.through(of, update, plain() if material else None)
        assert run.outcome == ("verified" if material else "no_change"), run.reasons
        latest = time.monotonic() + 20
        while daily.world.puts() == 0 and time.monotonic() < latest and not daily.failed:
            time.sleep(0.05)
        daily.stop.set()
        daily.join(20)
    assert daily.failed == [] and not daily.is_alive()
    # Each lane has exactly its own: one notebook of the day, and one or two of the Meeting.
    many = 2 if material else 1
    assert daily.world.puts() == 1 and rows(stage, "report_notebook_deliveries") == 1
    assert written(stage) == (many, many, many, many)
    editions = stage.comp.store.editions([stage.first.meeting_id])
    assert [one.state for one in editions] == [EditionState.CONFIRMED] * many
    assert stage.job(Phase.REFRESH).state is (JobState.VERIFIED if material else JobState.NO_CHANGE)
    # Nothing is left that somebody has to be told, and the watchdog finds nothing wrong.
    assert stage.sink.told == {}
    stage.plane()
    assert dog(stage).run() == ({}, 0)
    found |= {
        "kind": kind, "wall_seconds": round(time.perf_counter() - began, 1),
        "planned": planned(stage),
        "daily_lane": {"turns": daily.turns, "waited_for_the_lock": daily.waited},
    }  # fmt: skip
    for phase in found["planned"].values():
        assert phase["work_done"] >= phase["native_deadline"]
        assert phase["notebook_confirmed"] is None or (
            phase["notebook_confirmed"] >= phase["device_deadline"]
        )
    print("\nMEASURED " + json.dumps(found, sort_keys=True))


def unchanged(stage: NativeService, root: Path) -> Any:  # noqa: ANN401
    from tests.database.test_prep_notebook_service import PROJECT, SOURCES, register_files
    from tests.ddep_joint.invented import packet
    from tests.ddep_joint.service import in_series

    sources = (*SOURCES, *register_files(stage.url))
    return in_series(packet(root / "refresh", "refresh", sources), PROJECT)


def test_six_meetings_at_one_time_and_two_workers(cloned_database_url: str, tmp_path: Path) -> None:
    """The queue at its limit. Nobody answers the workers here, so no claim ends early.

    Never more than two at work. Every job is stored as missed, none is dropped, no prep is
    written without research, and each Meeting still gets its notebook without a prep in time.
    """
    stage = native(cloned_database_url, tmp_path)
    with stage.comp.engine.begin() as link:
        columns = [name for (name,) in link.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'knowledge'"
            " AND table_name = 'meetings' AND is_generated = 'NEVER'"
        ))]  # fmt: skip
        for number in range(5):
            said = ", ".join(
                f"'mtg_queue{number:012d}'" if name == "meeting_id"
                else f"{name} || ' {number}'" if name == "title" else name
                for name in columns
            )  # fmt: skip
            link.execute(text(
                f"INSERT INTO knowledge.meetings ({', '.join(columns)})"  # noqa: S608
                f" SELECT {said} FROM knowledge.meetings WHERE meeting_id = :id"
            ), {"id": stage.first.meeting_id})  # fmt: skip
        invited = "attendee_id, principal_id, meeting_id, email_normalized, added_at"
        link.execute(text(
            f"INSERT INTO knowledge.meeting_attendees ({invited})"  # noqa: S608
            " SELECT 'matt_' || substr(md5(a.attendee_id || m.meeting_id), 1, 24), a.principal_id,"
            " m.meeting_id, a.email_normalized, a.added_at FROM knowledge.meeting_attendees a,"
            " knowledge.meetings m WHERE a.meeting_id = :id AND m.meeting_id LIKE 'mtg_queue%'"
        ), {"id": stage.first.meeting_id})  # fmt: skip
    start, most, turns = stage.first.entry().start_at, 0, []
    ids = [stage.first.meeting_id, *(f"mtg_queue{number:012d}" for number in range(5))]
    claims: dict[str, float] = {}

    def jobs() -> list[PrepJob]:
        return [job for one in ids for job in stage.comp.ledger.latest_revision(one)]

    while stage.comp.clock.now < start:
        began = time.perf_counter()
        stage.plane()
        turns.append(time.perf_counter() - began)
        now = [job for job in jobs() if job.state is JobState.CLAIMED]
        most = max(most, len(now))
        for job in now:
            left = (start - stage.comp.clock.now).total_seconds() / 60
            claims.setdefault(f"{job.phase.value} {job.meeting_id}", left)
        stage.comp.clock.now += MINUTE
    stage.plane()
    alerts = dog(stage).run()[0]
    assert (alerts["initial_prep_missed"], alerts["refresh_missed"]) == (6, 6)
    stage.new_process()
    assert dog(stage).run() == ({}, 0)  # each once, also for a watchdog that knows nothing yet
    ends = Counter((job.phase, job.state) for job in jobs())
    sent = {
        one.meeting_id: (start - ensure_utc(one.confirmed_at)).total_seconds() / 60
        for one in stage.comp.store.editions(ids)
        if one.confirmed_at is not None and not one.prep_version
    }
    found = {
        "meetings": 6, "workers": 2, "most_claims_at_once": most,
        "first_claims_minutes_before_start": sorted(claims.values(), reverse=True),
        "ends": {f"{phase.value} {state.value}": n for (phase, state), n in ends.items()},
        "blank_notebooks_minutes_before_start": sorted(sent.values(), reverse=True),
        "turn_seconds": {"turns": len(turns), "longest": round(max(turns), 3)},
    }  # fmt: skip
    print("\nQUEUE " + json.dumps(found, sort_keys=True))
    assert most == 2
    assert sum(n for (phase, _), n in ends.items() if phase is Phase.INITIAL) == 6
    assert all(state is JobState.MISSED for _, state in ends)
    assert set(sent) == set(ids) and "missing_notebook" not in alerts
    assert written(stage)[1] == 0
