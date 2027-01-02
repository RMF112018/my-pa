"""MPI-DDEP I05: the synthetic days, the link between jobs and notebooks, and the guard rails."""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from my_pa.application.prep_handoff import Assignment
from my_pa.application.prep_notebook_link import job_link, prep_admission, refresh_check
from my_pa.domain.meeting.notebook_edition import EditionPhase, EditionState
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob, Stage, StageState
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.refresh_result import RefreshResult
from tests.ddep_integration.composition import (
    MINUTE,
    Composition,
    NotDisposableError,
    refuse_unless_disposable,
)
from tests.ddep_integration.day import (
    DST,
    DST_EXPECTED,
    EXPECTED,
    Day,
    brief,
    dst_day,
    main_day,
    reckoning,
    rules,
    sources,
)
from tests.ddep_integration.envelopes import envelope_for, newer, reseal

pytestmark = pytest.mark.database

MEET = DST["dst_morning"]


@pytest.mark.parametrize("which", ["main", "dst"])
def test_a_synthetic_day_comes_out_as_expected(
    cloned_database_url: str, tmp_path: Path, which: str
) -> None:
    run, expected = (main_day, EXPECTED) if which == "main" else (dst_day, DST_EXPECTED)
    answer = reckoning(run(cloned_database_url, tmp_path), expected)
    assert (answer["wrong"], answer["faults"]) == ([], [])
    assert answer["accounted_for"] == answer["meetings"] == len(expected)
    assert answer["most_slots_in_use"] <= answer["slots"] and answer["device"] == ["unknown"]


def prepared(url: str, root: Path) -> Composition:
    comp = Composition(url, root, MEET.start - 300 * MINUTE, rules())
    sources(comp, MEET, MEET.start - timedelta(days=4))
    comp.desk.briefs[(MEET.meeting_id, 1)] = brief(MEET.title)
    comp.put(MEET)
    return comp


def test_a_notebook_is_told_to_its_job_stage_by_stage_and_the_tablet_never(
    cloned_database_url: str, tmp_path: Path
) -> None:
    comp = prepared(cloned_database_url, tmp_path)
    day = Day(comp, {"dst_morning": MEET})
    seen = comp.store.occurrence(MEET.meeting_id)
    assert seen is not None and prep_admission(comp.ledger, seen) == "no_prep_job"
    day.until(MEET.start - 170 * MINUTE)
    (edition,) = comp.store.editions([MEET.meeting_id])
    first = next(
        j for j in comp.ledger.latest_revision(MEET.meeting_id) if j.phase is Phase.INITIAL
    )
    joined = job_link(comp.ledger, edition)
    assert joined is not None
    assert (joined.job_id, joined.job_edition_id) == (first.job_id, first.edition_id)
    assert joined.notebook_edition_id == edition.edition_id != joined.job_edition_id
    assert joined.body_sha256 == edition.prep_sha256 == first.body_sha256
    stages = {r.stage: r.state for r in first.receipts}
    assert {Stage.NATIVE, Stage.NAS, Stage.REMOTE_ACK, Stage.REMOTE_IDENTITY} <= set(stages)
    assert set(stages.values()) == {StageState.VERIFIED} and Stage.DEVICE not in stages
    known = len(first.receipts)
    day.step()
    again = comp.ledger.get(first.job_id)
    assert again is not None and len(again.receipts) == known  # each stage once
    # Nothing is said for a notebook of another text, time or Meeting.
    for wrong in (
        replace(edition, prep_sha256="0" * 64),
        replace(edition, prep_version=2),
        replace(edition, start_at=edition.start_at + MINUTE),
        replace(edition, meeting_id="mtg_" + "9" * 32),
    ):
        assert job_link(comp.ledger, wrong) is None


def test_only_a_prep_that_a_job_of_this_schedule_wrote_is_admitted(
    cloned_database_url: str, tmp_path: Path
) -> None:
    comp = prepared(cloned_database_url, tmp_path)
    day = Day(comp, {"dst_morning": MEET})
    day.until(MEET.start - 190 * MINUTE)
    seen = comp.store.occurrence(MEET.meeting_id)
    assert seen is not None and prep_admission(comp.ledger, seen) is None
    assert prep_admission(comp.ledger, replace(seen, prep_markdown="x")) == "prep_not_verified"
    moved = replace(seen.meeting, start_at=seen.start_at + MINUTE)
    answer = prep_admission(comp.ledger, replace(seen, meeting=moved))
    assert answer == "prep_job_of_another_time"
    comp.prep_by_hand(MEET, "## Purpose\n- Somebody else\n")
    later = comp.store.occurrence(MEET.meeting_id)
    assert later is not None and prep_admission(comp.ledger, later) == "prep_not_verified"
    assert refresh_check(comp.ledger, MEET.meeting_id) is None


def test_each_phase_is_held_to_what_was_frozen_when_it_was_claimed(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """A project's first prep and refresh, up to the admission of both to their notebooks."""
    comp = prepared(cloned_database_url, tmp_path)
    comp.projects[MEET.meeting_id] = "prj_" + "5" * 32
    frozen: list[tuple[Phase, Assignment]] = []
    claim, research = comp._assign, comp.envelope

    def assign(job: PrepJob) -> None:
        assert not comp.workers and (job.state, job.reason) == (JobState.CLAIMED, "claimed")
        claim(job)
        frozen.append((job.phase, comp.assignments[(job.job_id, job.attempt)]))

    def envelope(job: PrepJob, entry: RosterEntry) -> tuple[dict[str, Any], str | None]:
        assert frozen[-1] == (job.phase, comp.assignments[(job.job_id, job.attempt)])
        return research(job, entry)

    comp._assign, comp.envelope = assign, envelope  # type: ignore[method-assign]
    day = Day(comp, {"dst_morning": MEET})
    day.until(MEET.start - 170 * MINUTE)
    seen = comp.store.occurrence(MEET.meeting_id)
    assert seen is not None and prep_admission(comp.ledger, seen) is None
    (primary,) = comp.store.editions([MEET.meeting_id])
    assert (primary.phase, primary.state) == (EditionPhase.PRIMARY, EditionState.CONFIRMED)
    lanes = comp.desk.lanes[MEET.meeting_id]
    lanes["mail"] = (newer(lanes["mail"][0], version="v2"),)
    comp.desk.briefs[(MEET.meeting_id, 2)] = brief(MEET.title, "$870k")
    day.until(MEET.start - 40 * MINUTE)

    assert [phase for phase, _ in frozen] == [Phase.INITIAL, Phase.REFRESH]
    first, second = (asked for _, asked in frozen)
    assert first.project_id == second.project_id == "prj_" + "5" * 32
    jobs = {job.phase: job for job in comp.ledger.latest_revision(MEET.meeting_id)}
    before = jobs[Phase.INITIAL]
    assert first.prior is None and second.prior is not None
    assert second.prior.primary_edition_id == primary.edition_id != before.edition_id
    assert second.prior.prep_run_id == first.run_id != second.run_id
    assert second.prior.body_sha256 == before.body_sha256
    assert {phase: (j.state, j.prep_version) for phase, j in jobs.items()} == {
        Phase.INITIAL: (JobState.VERIFIED, 1), Phase.REFRESH: (JobState.VERIFIED, 2),
    }  # fmt: skip
    later = comp.store.occurrence(MEET.meeting_id)
    assert later is not None and later.prep_version == 2
    assert prep_admission(comp.ledger, later) is None
    assert comp.refusals == [] and len(comp.native.sent) == 2


@pytest.mark.parametrize("phase", list(Phase))
def test_a_worker_that_leaves_out_a_lane_writes_nothing_and_proves_nothing(
    cloned_database_url: str, tmp_path: Path, phase: Phase
) -> None:
    """All its receipts agree with each other. The lane it does not mention had changed."""
    comp = prepared(cloned_database_url, tmp_path)
    research = comp.envelope

    def envelope(
        job: PrepJob, entry: RosterEntry
    ) -> tuple[dict[str, Any], str | None, RefreshResult | None]:
        made, body, compared = research(job, entry)
        if job.phase is phase:
            made = envelope_for(
                job, entry, now=comp.clock.now, lanes=lanes, body=bodies.get(job.phase),
                prior=before(job), primary=comp.primary_of(job.meeting_id),
            )  # fmt: skip
            coverage = made["source_coverage"]
            coverage["required_lanes"].remove("mail")
            coverage["lanes"] = [x for x in coverage["lanes"] if x["lane_id"] != "mail"]
            return reseal(made), bodies.get(job.phase), None
        return made, body, compared

    def before(job: PrepJob) -> PrepJob | None:
        rows = comp.ledger.latest_revision(job.meeting_id)
        first = next(row for row in rows if row.phase is Phase.INITIAL)
        return first if job.phase is Phase.REFRESH else None

    lanes = comp.desk.lanes[MEET.meeting_id]
    bodies = {Phase.INITIAL: brief(MEET.title)}
    comp.envelope = envelope  # type: ignore[method-assign]
    day = Day(comp, {"dst_morning": MEET})
    day.until(MEET.start - 170 * MINUTE)
    lanes["mail"] = (newer(lanes["mail"][0], version="v2"),)
    day.until(MEET.start - 40 * MINUTE)
    refused = [reasons for _, said, reasons in comp.refusals if said == phase.value]
    assert refused and all("missing_lane:mail" in reasons for reasons in refused)
    assert len(comp.native.sent) == (0 if phase is Phase.INITIAL else 1)
    assert refresh_check(comp.ledger, MEET.meeting_id) is None


@pytest.mark.parametrize("stored", [True, False])
def test_a_lost_submit_is_found_when_it_landed_and_never_sent_again_by_itself(
    cloned_database_url: str, tmp_path: Path, stored: bool
) -> None:
    comp = prepared(cloned_database_url, tmp_path)
    (comp.native.lose_after if stored else comp.native.lose_before).add(MEET.meeting_id)
    day = Day(comp, {"dst_morning": MEET})
    day.until(MEET.start - 100 * MINUTE)
    first = next(
        j for j in comp.ledger.latest_revision(MEET.meeting_id) if j.phase is Phase.INITIAL
    )
    assert first.state is (JobState.VERIFIED if stored else JobState.UNCERTAIN)
    assert len(comp.native.sent) == 1 and len(comp.cloud.calls) == int(stored)


def test_the_composition_refuses_every_database_that_is_not_a_throwaway(
    cloned_database_url: str, tmp_path: Path
) -> None:
    refuse_unless_disposable(cloned_database_url)
    for url in (
        "postgresql+psycopg://u@db.example.com:5432/int_x",
        "postgresql+psycopg://u@localhost:5432/my_pa",
        "postgresql+psycopg://u@localhost:5432/hb_production",
    ):
        with pytest.raises(NotDisposableError, match="throwaway"):
            refuse_unless_disposable(url)
    comp = prepared(cloned_database_url, tmp_path)
    with pytest.raises(NotDisposableError, match="holds Meetings"):
        refuse_unless_disposable(cloned_database_url)
    with comp.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM knowledge.meetings")) == 1


def test_nothing_in_the_product_composes_the_candidate_or_knows_the_simulation() -> None:
    """The new parts may use each other. Only the worker uses them, through their bootstrap.

    That bootstrap makes no step unless the settings switch one on (test_prep_notebook_service).
    """
    root = Path(__file__).resolve().parents[2]
    parts = {
        "my_pa.application.prep_dispatch",
        "my_pa.application.prep_worker",
        "my_pa.application.notebook_preflight",
        "my_pa.application.open_items",
        "my_pa.application.brief_items",
        "my_pa.application.research_receipts",
        "my_pa.application.research_admission",
        "my_pa.application.sci_receipts",
        "my_pa.application.prep_handoff",
        "my_pa.application.joint_research",
        "my_pa.application.joint_research_bridge",
        "my_pa.application.joint_research_closure",
        "my_pa.application.prep_notebook_link",
        "my_pa.application.meeting_notebook_editions",
        "my_pa.application.notebook_notices",
        "my_pa.infrastructure.persistence.meeting_notebook_editions",
        "my_pa.infrastructure.meeting_notebooks.edition_rmapi",
        "my_pa.application.prep_handover",
        "my_pa.infrastructure.persistence.prep_sources",
        "my_pa.bootstrap.prep_notebooks",
        "my_pa.bootstrap.prep_logins",
        "my_pa.application.real_research",
        "my_pa.infrastructure.database.prep_roles",
        "my_pa.application.brief_document",
        "my_pa.application.brief_reading",
        "my_pa.application.research_basis",
        "my_pa.application.prep_write",
        "my_pa.infrastructure.persistence.prep_writes",
        "my_pa.application.prep_service",
        "my_pa.application.research_codec",
        "my_pa.application.research_stores",
        "my_pa.infrastructure.persistence.prep_service",
        "my_pa.application.prep_enrollment",
        "my_pa.application.prep_watchdog",
        "my_pa.bootstrap.prep_ownership",
        "my_pa.bootstrap.prep_watch",
        "my_pa.infrastructure.persistence.prep_watch",
        "my_pa.application.meeting_research_exchange",
        "my_pa.application.research_exchange",
        "my_pa.infrastructure.research_exchange_folder",
        "my_pa.infrastructure.persistence.research_exchange",
        "my_pa.application.reading_list",
        "my_pa.application.claim_check",
        "my_pa.application.research_request",
        "my_pa.application.source_reader",
        "my_pa.infrastructure.persistence.reading_sources",
    }
    own = {root / "src" / f"{name.replace('.', '/')}.py" for name in parts}
    found = []
    for path in [*(root / "src").rglob("*.py"), *(root / "apps").rglob("*.py")]:
        tree = ast.parse(path.read_text())
        names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        names |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        used = names & parts
        if path == root / "apps" / "worker.py":
            used -= {"my_pa.bootstrap.prep_notebooks"}
        if path.name == "meeting_notebooks.py":  # the older step leaves to the new what it owns
            used -= {"my_pa.bootstrap.prep_ownership"}
        if path.name == "unit_of_work.py":  # it offers every repository, and uses none itself
            used -= {"my_pa.infrastructure.persistence.prep_writes"}
        if path == root / "src" / "my_pa" / "bootstrap" / "daily_start.py":
            # The briefing's start shares the mail account, the notice inbox and the count
            # of the hour's runs, and no more.
            taken = {
                (n.module, a.name)
                for n in ast.walk(tree)
                if isinstance(n, ast.ImportFrom) and n.module in parts
                for a in n.names
            }
            if taken == {
                ("my_pa.bootstrap.prep_notebooks", "wake_mail"),
                ("my_pa.infrastructure.persistence.prep_watch", "SqlNoticeInbox"),
                ("my_pa.infrastructure.persistence.research_exchange", "SqlResearchExchange"),
            }:
                used -= {module for module, _ in taken}
        if any(name.startswith("tests") for name in names) or (used and path not in own):
            found.append(path.relative_to(root).as_posix())
    assert found == []
