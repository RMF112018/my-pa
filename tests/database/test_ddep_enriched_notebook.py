"""MPI-DDEP NCS-10: a brief with layout codes through the whole isolated composition.

Composer's check, handoff check, commit, stored prep and its run, exact read, pages, receipt
and mock cloud, over one throwaway database. Then what a refresh may and may not do (NCS-09).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import text

from my_pa.domain.meeting.notebook_binding import LayoutIdentity
from my_pa.domain.meeting.notebook_edition import EditionPhase, EditionState
from my_pa.domain.meeting.prep_dispatch import JobState, Phase
from tests.ddep_integration.composition import MINUTE, Meet
from tests.ddep_integration.day import DST, Day, brief, rules, sources
from tests.ddep_integration.enriched import BRIEFS, EnrichedComposition
from tests.ddep_integration.envelopes import newer, sha
from tests.ddep_integration.open_items import sixty

pytestmark = pytest.mark.database

STANDUP = "Fictional Standup"


def prepared(url: str, root: Path, title: str = STANDUP) -> tuple[EnrichedComposition, Day, Meet]:
    meet = replace(DST["dst_morning"], title=title)
    comp = EnrichedComposition(url, root, meet.start - 300 * MINUTE, rules())
    sources(comp, meet, meet.start - timedelta(days=4))
    comp.desk.briefs[(meet.meeting_id, 1)] = BRIEFS[title]
    if title == STANDUP:
        comp.open_items = {meet.meeting_id: sixty(meet.start - 1 * MINUTE)}
    comp.put(meet)
    return comp, Day(comp, {"dst_morning": meet}), meet


@pytest.mark.parametrize("title", BRIEFS)
def test_ncs10_a_coded_brief_reaches_one_notebook_by_its_exact_version(
    cloned_database_url: str, tmp_path: Path, title: str
) -> None:
    comp, day, meet = prepared(cloned_database_url, tmp_path, title)
    day.until(meet.start - 170 * MINUTE)
    (edition,) = comp.store.editions([meet.meeting_id])
    assert (edition.phase, edition.state) == (EditionPhase.PRIMARY, EditionState.CONFIRMED)
    job = next(j for j in comp.ledger.latest_revision(meet.meeting_id) if j.phase is Phase.INITIAL)
    seen, receipt = comp.store.occurrence(meet.meeting_id), edition.layout
    assert seen is not None and receipt is not None and comp.checks[-1].reasons == ()
    # The job, the store and the receipt name one version, by ids and by both digests.
    assert job.prep_version_id == seen.prep_version_id == receipt["prep_version_id"]
    assert job.prep_run_id == seen.prep_run_id == receipt["prep_run_id"]
    assert job.submitted_digest == seen.prep_brief_sha256 == receipt["brief_sha256"]
    assert receipt["brief_sha256"] == sha(BRIEFS[title]) == comp.checks[-1].brief_sha256
    assert job.body_sha256 == receipt["stored_body_sha256"] == sha(seen.prep_markdown or "")
    assert receipt["brief_sha256"] != receipt["stored_body_sha256"]
    assert receipt["run_content_sha256"] == sha(f"run:{sha(BRIEFS[title])}")
    assert receipt["status"] == "isolated_render_only" and receipt["warnings"] == []
    sent = comp.cloud.docs[edition.remote_path].pdf
    assert len(comp.cloud.calls) == 1 and receipt["pdf_bytes"] == len(sent)
    if title == STANDUP:
        items = comp.item_checks[-1].record
        assert items["shown_once"] == 60
        assert all(row["agrees"] for row in items["rows"])  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("old", "new", "why"),
    [
        ("| Pike Electric | Open |", "| Evan Bode | Open |", "open_item_owner_differs"),
        ("51 of 60 items", "45 of 60 items", "open_item_sum_differs"),
    ],
)
def test_f3_a_table_that_the_record_does_not_bear_out_is_never_written(
    cloned_database_url: str, tmp_path: Path, old: str, new: str, why: str
) -> None:
    comp, day, meet = prepared(cloned_database_url, tmp_path)
    assert old in BRIEFS[STANDUP]
    comp.desk.briefs[(meet.meeting_id, 1)] = BRIEFS[STANDUP].replace(old, new, 1)
    day.until(meet.start - 170 * MINUTE)
    assert comp.native.sent == [] and comp.native.history(meet.meeting_id) == ()
    (reasons,) = {reasons for *_, reasons in comp.refusals}
    assert len(reasons) == 1 and reasons[0].startswith(f"items:{why}:")
    assert comp.cloud.calls == [] and comp.store.editions([meet.meeting_id]) == ()


@pytest.mark.parametrize("what", ["renderer", "nobody_checked", "somebody_else"])
def test_ncs07_a_coded_prep_that_cannot_be_bound_sends_nothing(
    cloned_database_url: str, tmp_path: Path, what: str
) -> None:
    comp, day, meet = prepared(cloned_database_url, tmp_path)
    if what == "nobody_checked":
        comp.check_layout = lambda entry, body: None  # type: ignore[method-assign]
    day.until(meet.start - 200 * MINUTE, notebooks=False)
    if what == "somebody_else":
        comp.prep_by_hand(meet, BRIEFS[STANDUP])
    if what == "renderer":
        assert comp.pinned is not None
        comp.installed = LayoutIdentity(comp.pinned.template_sha256, "c" * 64)
    day.until(meet.start - 170 * MINUTE)
    assert comp.cloud.calls == []
    editions = comp.store.editions([meet.meeting_id])
    if what == "renderer":
        (held,) = editions
        assert (held.state, held.reason) == (EditionState.HELD, "layout_another_renderer_sha256")
        # It stays so after a restart, and is made once when the accepted renderer is back.
        comp.restart()
        day.step()
        assert comp.cloud.calls == []
        comp.installed = comp.pinned
        day.step()
        assert len(comp.cloud.calls) == 1
    else:
        assert editions == ()
    if what == "nobody_checked":
        assert {why for *_, reasons in comp.refusals for why in reasons} == {"layout_not_checked"}


NEW_LAYOUT = BRIEFS[STANDUP].replace("**Decision:** Confirm", "Decision: **Confirm**")
NEW_FACT = BRIEFS[STANDUP].replace("Confirm responsibility", "The budget is $870k: confirm it")


@pytest.mark.parametrize(
    ("case", "coded", "source", "second", "preps", "updates", "refresh"),
    [
        ("N1 nothing new", True, None, None, 1, 0, "no_change_verified"),
        ("N1 only the form", True, None, NEW_LAYOUT, 1, 0, "no_change_verified"),
        ("N2 not read to its end", True, "future", NEW_FACT, 1, 0, "not_checked"),
        ("N3 changed, no codes", False, "v2", "legacy", 2, 1, "not_checked"),
        # The worker of this day says that something changed and hands over no comparison.
        ("N4 changed, codes", True, "v2", NEW_FACT, 2, 0, "held_unproven_comparison"),
        ("N4 changed, codes come", False, "v2", NEW_FACT, 2, 0, "held_unproven_comparison"),
        ("N4 changed, codes go", True, "v2", "legacy", 2, 0, "held_unproven_comparison"),
    ],
)
def test_ncs09_a_refresh_changes_what_was_sent_only_where_a_change_is_proven(
    cloned_database_url: str,
    tmp_path: Path,
    case: str,
    coded: bool,
    source: str | None,
    second: str | None,
    preps: int,
    updates: int,
    refresh: str,
) -> None:
    comp, day, meet = prepared(cloned_database_url, tmp_path)
    if not coded:
        comp.desk.briefs[(meet.meeting_id, 1)] = brief(STANDUP)
    day.until(meet.start - 170 * MINUTE)
    (primary,) = comp.store.editions([meet.meeting_id])
    first = comp.cloud.docs[primary.remote_path].pdf
    day.notices.clear()
    if second is not None:
        body = brief(STANDUP, "$870k") if second == "legacy" else second
        comp.desk.briefs[(meet.meeting_id, 2)] = body
    lanes = comp.desk.lanes[meet.meeting_id]
    if source is not None:
        later = {"available_at": meet.start} if source == "future" else {}
        lanes["mail"] = (replace(newer(lanes["mail"][0], version="v2"), **later),)
    day.until(meet.start - 5 * MINUTE)
    assert len(comp.native.history(meet.meeting_id)) == preps, case
    editions = comp.store.editions([meet.meeting_id])
    assert [e.phase for e in editions].count(EditionPhase.UPDATE) == updates, case
    assert len(comp.cloud.calls) == 1 + updates, case
    # The first notebook is as it was, whatever came later.
    assert comp.cloud.docs[primary.remote_path].pdf == first
    assert comp.status(meet)["refresh"] == refresh, case
    # A held change is told once when it is found and once at the deadline; the rest is silent.
    told = [(n["code"], n["milestone"]) for n in day.notices]
    held = refresh.startswith("held_")
    assert told == [(refresh, m) for m in ("found", "update_deadline")] * held, case
    jobs = {job.phase: job for job in comp.ledger.latest_revision(meet.meeting_id)}
    assert (jobs[Phase.REFRESH].state is JobState.VERIFIED) is (preps == 2), case


def test_f1_an_update_that_nobody_can_judge_is_told_and_changes_nothing(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """The reviewer's counterexample on the real service and ledger: a newer coded prep, no
    comparison of its sources, over a restart, a second process, the deadline and the start."""
    comp, day, meet = prepared(cloned_database_url, tmp_path)
    day.until(meet.start - 170 * MINUTE)
    (primary,) = comp.store.editions([meet.meeting_id])
    pdf, calls = comp.cloud.docs[primary.remote_path].pdf, len(comp.cloud.calls)
    seen = comp.store.occurrence(meet.meeting_id)
    assert seen is not None
    comp.prep_by_hand(meet, NEW_FACT)
    comp.clock.now = meet.start - 160 * MINUTE
    stale = comp.store.editions([meet.meeting_id])  # what a second process has read
    first = comp.editions.run()
    (notice,) = first.notices
    assert (notice["code"], notice["milestone"]) == ("held_unproven_comparison", "found")
    assert (notice["prior_prep_version"], notice["prep_version"]) == (1, 2)
    assert notice["prior_prep_run_id"] == primary.prep_run_id == seen.prep_run_id
    assert (notice["edition_id"], notice["prep_admitted"]) == (primary.edition_id, False)
    # The second process stores over the row version it read, and so stores and tells nothing.
    assert not comp.store.replace(replace(stale[0], row_version=2), stale[0].row_version)
    comp.restart()
    assert comp.editions.run().notices == comp.editions.run().notices == ()
    assert comp.status(meet)["held_refresh"]["recorded"] is True
    told = []
    for left in (46, 45, 44, 1, 0, -1):
        comp.clock.now = meet.start - left * MINUTE
        comp.restart()
        told += [(left, n["milestone"]) for n in comp.editions.run().notices]
    assert told == [(45, "update_deadline"), (0, "meeting_start")]
    status = comp.status(meet)
    assert status["refresh"] == "held_unproven_comparison" in status["alerts"]
    (after,) = comp.store.editions([meet.meeting_id])
    assert (after.edition_id, after.pdf_sha256, after.prep_version, after.state) == (
        primary.edition_id, primary.pdf_sha256, 1, EditionState.CONFIRMED,
    )  # fmt: skip
    assert len(after.held_refreshes) == 1 and "$870k" not in str(after.held_refreshes)
    assert comp.cloud.docs[primary.remote_path].pdf == pdf and len(comp.cloud.calls) == calls
    assert len(comp.native.history(meet.meeting_id)) == 2


def test_the_stored_ids_are_the_databases_own(cloned_database_url: str, tmp_path: Path) -> None:
    comp, day, meet = prepared(cloned_database_url, tmp_path)
    day.until(meet.start - 200 * MINUTE)
    with comp.engine.connect() as connection:
        run = connection.execute(
            text(
                "SELECT run_id, prep_version_id, brief_sha256, item_count FROM knowledge.prep_runs"
            )
        ).one()
    (version,) = comp.native.history(meet.meeting_id)
    assert (run.run_id, run.prep_version_id) == (version.prep_run_id, version.prep_version_id)
    assert (run.brief_sha256, run.item_count) == (version.digest, 5)
