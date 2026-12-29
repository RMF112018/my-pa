"""MPI-DDEP 07 COR R01: the SCI side's rules beside ours, on invented records only."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from my_pa.application.joint_research import LANES, coverage_rows
from tests.ddep_joint import sci_cor
from tests.unit.test_joint_closure import _case, _run, observed
from tests.unit.test_joint_correction_controls import a_day, judge, kinds

PEER = sci_cor.load()
CUTOFF = "2027-01-19T07:45:00Z"
MAIL = {"message_id": "M1", "origin_message_id": "M1", "sent_at": "2027-01-18T12:00:00Z",
        "body": "Do alpha. Reply beta."}  # fmt: skip


def bound(span: tuple[int, int], text: str, ordinal: int = 1) -> dict[str, Any]:
    made: dict[str, Any] = PEER.contract.bind_obligation(
        MAIL, "invented", span, text, ordinal, "T", "s"
    )
    return made


def test_only_the_files_that_came_are_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in sci_cor.PINS:
        data = (sci_cor.FOLDER / f"{name}.py.txt").read_bytes()
        (tmp_path / f"{name}.py.txt").write_bytes(data)
    monkeypatch.setattr(sci_cor, "FOLDER", tmp_path)
    assert sci_cor.load().contract.digest("x") == PEER.contract.digest("x")
    (tmp_path / "sci_html_renderer.py.txt").write_bytes(data + b"\n")
    with pytest.raises(RuntimeError, match="sci_html_renderer"):
        sci_cor.load()


def test_two_obligations_of_one_message_keep_their_names_in_any_order() -> None:
    one, two = bound((0, 8), "Do alpha"), bound((10, 20), "Reply beta", 2)
    names = PEER.contract.reconcile([one, two], {}, {})
    assert names == PEER.contract.reconcile([two, one, one], {}, {})
    assert len({row["obligation_id"] for row in names.values()}) == 2
    assert len({row["action_id"] for row in names.values()}) == 2
    with pytest.raises(ValueError, match="ID collision"):
        PEER.contract.reconcile([one, two], {}, {one["key"]: "same", two["key"]: "same"})
    with pytest.raises(ValueError, match="forward cannot create origin"):
        PEER.contract.bind_obligation(
            {**MAIL, "message_id": "F"}, "invented", (0, 8), "Do alpha", 1, "T", "s"
        )


def verdicts(got: Any, evidence: Any) -> dict[tuple[str, ...], str]:  # noqa: ANN401
    answer = {}
    for report in got.reports:
        for cell in got.plan.cells(report["lane"]):
            terms = sci_cor.coverage_terms(got.plan, report, evidence, cell)
            try:
                said = PEER.contract.verify_coverage(*terms, CUTOFF, pipeline="daily")
            except ValueError as error:
                said = str(error)
            answer[tuple(cell)] = said
    return answer


@pytest.mark.parametrize(
    ("read_from", "said"),
    [("2027-01-12T05:00:00Z", "conformant"), (None, "no_coverage_start"),
     ("2027-01-13T05:00:00Z", "another_coverage_start")],
)  # fmt: skip
def test_both_sides_say_the_same_of_every_cell(
    tmp_path: Path, read_from: str | None, said: str
) -> None:
    got, evidence, reasons = a_day(tmp_path, read_from)
    both = verdicts(got, evidence)
    assert both.keys() == {tuple(cell) for cell in got.plan.cells()}
    assert set(both.values()) == {said}
    assert kinds(reasons) == (set() if said == "conformant" else {said})


def test_an_index_that_is_silent_on_its_dates_proves_no_window(tmp_path: Path) -> None:
    def silent(folder: Path) -> None:
        for lane in LANES:
            path = folder / f"{lane}.json"
            plane = json.loads(path.read_bytes())
            for part in plane["enumeration"]["partitions"].values():
                del part["window"]
            data = json.dumps(plane).encode()
            path.write_bytes(data)
            listed = folder / "ROLE_ALL_MANIFEST.json"
            manifest = json.loads(listed.read_bytes())
            for row in manifest["authorized_source_files"]:
                if row["path"].endswith(f"/{lane}.json"):
                    row.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
            listed.write_text(json.dumps(manifest))

    got, evidence, reasons = a_day(tmp_path, change=silent)
    assert kinds(reasons) == kinds(judge(got, evidence)) == {"window_not_read"}
    rows = coverage_rows(got.plan, got.reports, evidence)
    # The plan has a start. It must not turn up as one that was read.
    assert {(row["read_start"], row["status"]) for row in rows} == {(None, "held")}
    assert set(verdicts(got, evidence).values()) == {"window_not_read"}


def test_a_closure_here_is_a_closure_there(tmp_path: Path) -> None:
    case = _case(tmp_path)
    trace = _run(case)[1]
    terms = sci_cor.edge_terms(trace, observed(case)[0])
    said = PEER.contract.verify_question_edge(*terms, CUTOFF)
    assert said == "closed_transmission_receipt_only"
    question, edge, source = terms
    with pytest.raises(ValueError, match="answer scope mismatch"):
        PEER.contract.verify_question_edge(question, edge | {"answer_scope": "x"}, source, CUTOFF)


def _sidecars(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "role": lane, "status": "UNKNOWN_NO_ATTESTATION", "attestation_utc": None,
            "original_return_pins": [{"sha256": f"return of {lane}"}],
            "rows": [
                {**{k: row[k] for k in ("topic_id", "lane", "scope_id")},
                 "kind": "standing_or_carry", "original_reported_start": None,
                 "independently_observed_start": None}
                for row in rows if row["lane"] == lane
            ],
        }
        for lane in LANES
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("change", "fault"),
    [
        (lambda s: None, None),
        (lambda s: s.pop(), "not_one_for_each_lane"),
        (lambda s: s.append(s[0]), "not_one_for_each_lane"),
        (lambda s: s[0]["rows"].pop(), "other_cells_than_the_crosswalk"),
        (lambda s: s[0]["rows"][0].update(kind="extension"), "other_cells_than_the_crosswalk"),
        (lambda s: s[0].update(status="ATTESTED"), "states_a_start"),
        (lambda s: s[0]["rows"][0].update(independently_observed_start=CUTOFF), "states_a_start"),
        (lambda s: s[0]["original_return_pins"].clear(), "of_another_return"),
    ],
)
def test_an_unknown_changes_nothing_and_a_wrong_one_is_named(
    tmp_path: Path, change: Callable[[list[dict[str, Any]]], object], fault: str | None
) -> None:
    got, evidence, _ = a_day(tmp_path, None)
    rows = coverage_rows(got.plan, got.reports, evidence)
    sidecars = _sidecars(rows)
    change(sidecars)
    answer = sci_cor.adjudicate(
        rows, [json.dumps(one).encode() for one in sidecars],
        {lane: f"return of {lane}" for lane in LANES},
    )  # fmt: skip
    assert answer["daily_return"] == "held"
    assert answer["standing_and_carried"] == {
        "rows": len(rows), "conformant": 0, "held": len(rows),
    }  # fmt: skip
    if fault is None:
        assert answer["faults"] == []
    else:
        assert any(one.startswith(fault) for one in answer["faults"])


def test_the_briefing_shows_each_item_once_and_leaves_none_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logo = b"invented"
    for name in ("SHA_COLOR", "SHA_WHITE"):
        monkeypatch.setattr(PEER.renderer, name, hashlib.sha256(logo).hexdigest())
    items = [{"id": n, "title": f"Title {n}", "text": f"Text {n} <b>", "cite": "Log, line 3"}
             for n in ("a", "b")]  # fmt: skip
    layout = {
        "date_label": "Tuesday", "cutoff_label": "2:45 AM",
        "items": {"a": {"category": "Action", "urgent": True}, "b": {"category": "Update"}},
        "groups": [{"title": "First", "items": ["a", "b"]}],
    }  # fmt: skip
    page = PEER.renderer.render({"brief": items}, layout, logo, logo)
    assert [page.count(f"Text {n} &lt;b&gt;") for n in ("a", "b")] == [1, 1]
    assert "<script" not in page and "http" not in page
    for groups in ([{"title": "First", "items": ["a"]}],
                   [{"title": "First", "items": ["a", "b", "a"]}]):  # fmt: skip
        with pytest.raises(ValueError, match=r"item|material"):
            PEER.renderer.render({"brief": items}, {**layout, "groups": groups}, logo, logo)
    with pytest.raises(ValueError, match="unverified logo"):
        PEER.renderer.render({"brief": items}, layout, logo, b"another")
