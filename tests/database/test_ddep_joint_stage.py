"""MPI-DDEP 07: a researched prep and its refresh, up to the mock notebook cloud.

The returns are scripted (`tests.ddep_joint.invented`): this proves what may be written, never
how good a brief is.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.joint_research import PlanError
from my_pa.domain.meeting.prep_dispatch import Phase
from tests.ddep_joint.invented import (
    BRIEF,
    LATE,
    LOG,
    SOURCES,
    UPDATE,
    answer,
    packet,
    source,
)
from tests.ddep_joint.packets import Packet
from tests.ddep_joint.receipts import simulated
from tests.ddep_joint.stage import Done, Stage, sha
from tests.unit.test_joint_restatement import pair, raw

pytestmark = pytest.mark.database


def first(url: str, root: Path, **made: Any) -> tuple[Stage, Done]:  # noqa: ANN401
    of = packet(root / "initial", **made)
    stage = Stage(url, root / "files", of)
    given = answer(of, stage.request(of))
    return stage, stage.run(of, json.dumps(given).encode(), BRIEF)


def again(
    stage: Stage, of: Packet, kind: str, body: bytes | None, **said: Any  # noqa: ANN401
) -> Done:  # fmt: skip
    given = answer(of, stage.request(of), kind, attempt="w2", **said)
    return stage.run(of, json.dumps(given).encode(), body)


def _log(**changes: Any) -> tuple[dict[str, Any], ...]:  # noqa: ANN401
    newer = SOURCES[1] | {"version": "2", "available_at": LATE} | changes
    return (SOURCES[0], SOURCES[1], newer, SOURCES[2])


DATE, FORM = LOG.replace("22", "25"), LOG.replace("Gate B", "**Gate B**")
NOISE = source("fern-lunch", "CORRESPONDENCE", "Lunch\n\nSoup today.\n", available_at=LATE,
               effective_at=None)  # fmt: skip
ASIDE = [{"source": "fern-lunch@1", "lane": "CORRESPONDENCE", "scope_id": "scope-fern",
          "reason": "a lunch menu"}]  # fmt: skip


@pytest.mark.parametrize(
    ("sources", "kind", "body", "said", "outcome", "reason"),
    [
        (_log(text=DATE), "material_delta", UPDATE, {}, "verified", ""),
        # Same words, but the log no longer rules: that matters, and the brief has to say so.
        (_log(authority="superseded"), "material_delta", UPDATE, {}, "verified", ""),
        (_log(authority="superseded"), "verified_no_change", None, {}, "refused_by_bridge",
         "no_change_but_standing"),
        (_log(authority="superseded"), "material_delta", BRIEF, {}, "refused_by_bridge",
         "material_change_without_an_update"),
        (SOURCES, "verified_no_change", None, {}, "no_change", ""),
        (_log(text=FORM), "verified_no_change", None, {}, "reviewed_unchanged", ""),
        (_log(text=FORM), "material_delta", UPDATE, {}, "refused_by_bridge",
         "a_change_only_in_form"),
        (_log(text=DATE), "verified_no_change", None, {}, "refused_by_bridge",
         "no_change_but_content"),
        (_log(text=DATE), "material_delta", UPDATE, {"cites": "fern-mail"}, "refused_by_bridge",
         "change_not_explained_by_a_claim"),
        ((*SOURCES, NOISE), "verified_no_change", None, {"set_aside": ASIDE},
         "reviewed_unchanged", ""),
        ((*SOURCES, NOISE), "verified_no_change", None, {}, "refused_by_bridge",
         "no_change_but_new"),
        (SOURCES[:2], "verified_no_change", None, {}, "refused_by_bridge", "gone"),
        (SOURCES, "held", None, {"limitations": ["the log was locked"]}, "held",
         "the log was locked"),
    ],
    ids=["new_date","log_no_longer_rules","standing_called_no_change","standing_without_an_update","nothing_changed","form_only","form_called_material","date_called_no_change","claim_from_an_unchanged_source","noise_set_aside","noise_not_mentioned","source_gone","held"],
)  # fmt: skip
def test_a_refresh_writes_only_for_a_change_that_a_source_shows(
    cloned_database_url: str, tmp_path: Path, sources: tuple[dict[str, Any], ...], kind: str,
    body: bytes | None, said: dict[str, Any], outcome: str, reason: str,
) -> None:  # fmt: skip
    stage, one = first(cloned_database_url, tmp_path)
    assert (one.outcome, one.reasons) == ("verified", ())
    (primary,) = stage.notebooks()
    assert (primary["phase"], primary["state"]) == ("primary", "confirmed")
    assert primary["mock_cloud_sha256"] == primary["pdf_sha256"]
    # Two digests of one brief: what was submitted, and the text with its footer.
    assert stage.prior is not None and stage.prior.body_sha256 != sha(BRIEF)
    assert stage.prior.body_sha256 == primary["prep_sha256"] == sha(stage.stored_brief().encode())

    two = again(stage, packet(tmp_path / "refresh", "refresh", sources), kind, body, **said)
    assert two.outcome == outcome
    assert any(why.startswith(reason) for why in two.reasons) if reason else two.reasons == ()
    wrote = outcome == "verified"
    assert len(stage.comp.native.sent) == len(stage.comp.cloud.calls) == 1 + wrote
    editions = stage.notebooks()
    assert editions[0] == primary and [e["phase"] for e in editions] == (
        ["primary", "update"] if wrote else ["primary"]
    )
    assert {e["device"] for e in editions} == {"unknown"}
    if wrote:
        assert editions[1]["parent"] == primary["edition_id"]
        assert two.request["binding"]["prior_prep"]["primary_edition_id"] == primary["edition_id"]
        # One result: the job kept what the comparison found, and the update tells that.
        jobs = stage.comp.ledger.latest_revision(stage.first.meeting_id)
        (job,) = [one for one in jobs if one.phase is Phase.REFRESH]
        assert two.compared is not None and two.compared.delta is not None
        assert (job.result_kind, job.delta) == ("material_delta", two.compared.delta)
    elif two.compared is not None:
        assert (two.compared.kind, two.compared.delta) == ("verified_no_change", None)
        assert two.envelope is not None and two.envelope["result_kind"] == "verified_no_change"
    if two.envelope is not None and outcome != "held":
        assert two.sidecar["prior_digests"] == {
            "submitted": sha(BRIEF), "stored": stage.prior.body_sha256,
        }  # fmt: skip
        assert two.sidecar["research_said"]["result_kind"] == kind


def test_a_first_prep_with_a_missing_source_is_held_and_has_no_refresh(
    cloned_database_url: str, tmp_path: Path
) -> None:
    """The reader knows of the missing source; the worker says nothing of it."""
    stage, one = first(
        cloned_database_url, tmp_path, unavailable={"DOCUMENTS": "the constraints log"}
    )
    assert one.outcome == "refused_by_bridge"
    assert "source_unavailable:DOCUMENTS:T1" in one.reasons
    assert stage.comp.native.sent == [] and stage.notebooks() == []
    with pytest.raises(PlanError, match="no_first_prep"):
        stage.request(packet(tmp_path / "refresh", "refresh"))


@pytest.mark.parametrize(
    ("change", "outcome", "reason"),
    [
        ({"request_sha256": "0" * 64}, "return_unreadable", "the return of another packet"),
        ({"attempt_id": "w1"}, "child_not_started", "attempt_used_before"),
    ],
    ids=["another_request", "attempt_of_the_first_prep"],
)
def test_a_return_counts_for_its_own_request_and_once(
    cloned_database_url: str, tmp_path: Path, change: dict[str, str], outcome: str, reason: str
) -> None:
    stage, one = first(cloned_database_url, tmp_path)
    assert one.outcome == "verified"
    of = packet(tmp_path / "refresh", "refresh", _log(text=DATE))
    given = answer(of, stage.request(of), "material_delta", attempt="w2") | change
    two = stage.run(of, json.dumps(given).encode(), UPDATE)
    assert two.outcome == outcome and two.reasons[0].startswith(reason)
    assert len(stage.comp.native.sent) == 1 and len(stage.notebooks()) == 1
    # Nobody tries again by itself: the cutoff of this refresh is over.
    with pytest.raises(RuntimeError, match="not offered before the cutoff"):
        stage.run(of, json.dumps(given).encode(), UPDATE)


@pytest.mark.parametrize(
    ("case", "outcome"),
    [("first", "held"), ("restated", "verified"), ("changed", "restatement"),
     ("alone", "return_unreadable")],
)  # fmt: skip
def test_only_a_restatement_beside_its_first_return_is_written(
    cloned_database_url: str, tmp_path: Path, case: str, outcome: str
) -> None:
    of, request, old, new = pair(tmp_path)
    stage = Stage(cloned_database_url, tmp_path / "files", of)
    assert stage.request(of) == request
    new["restatement"]["of_prep_sha256"] = sha(BRIEF)
    if case == "changed":
        new["claims"][0]["assertion"] = "Gate B opens on January 25."
    given = old if case == "first" else new
    before = None if case in ("first", "alone") else (raw(old), BRIEF)
    done = stage.run(of, raw(given), BRIEF, before)
    assert done.outcome == outcome
    written = outcome == "verified"
    assert len(stage.notebooks()) == len(stage.comp.native.history(of.meeting_id)) == int(written)
    if written:
        assert done.child["seconds"] == 15 * 60


@pytest.mark.parametrize("given", [True, False])
def test_f2_f5_only_a_run_with_its_receipts_is_written(
    cloned_database_url: str, tmp_path: Path, given: bool
) -> None:
    of = packet(tmp_path / "p")
    stage = Stage(cloned_database_url, tmp_path / "files", of)
    stage.receipts = simulated if given else lambda got, evidence: None
    done = stage.run(of, json.dumps(answer(of, stage.request(of))).encode(), BRIEF)
    assert (done.outcome == "verified") is given
    assert len(stage.comp.native.history(of.meeting_id)) == int(given)
    assert given or "no_receipts" in str(done.reasons)


def test_c3_a_run_judged_as_historical_is_never_handed_over(
    cloned_database_url: str, tmp_path: Path
) -> None:
    of = packet(tmp_path / "p")
    stage = Stage(cloned_database_url, tmp_path / "files", of)
    stage.historical = True
    done = stage.run(of, json.dumps(answer(of, stage.request(of))).encode(), BRIEF)
    assert (done.outcome, done.reasons) == (
        "refused_by_bridge", ("not_admitted_by_its_receipts",),
    )  # fmt: skip
    assert stage.comp.native.history(of.meeting_id) == () and stage.comp.native.sent == []
    assert stage.notebooks() == [] and stage.comp.cloud.calls == []
