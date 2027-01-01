"""MPI-DDEP 08: what is told of an answer that was handed in, and in which words."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from my_pa.application.meeting_research_exchange import MeetingResearch
from my_pa.application.prep_service import _told  # the rule for every reason of a run
from my_pa.domain.meeting.prep_dispatch import JobState


def result(outcome: str | None, attempt: int = 1) -> dict[str, Any] | None:
    run = SimpleNamespace(attempt=attempt, outcome=outcome, reasons=("why",))
    nothing: Any = None
    runs: Any = SimpleNamespace(of_job=lambda job_id: [run])
    asked: Any = SimpleNamespace(job_id="j", job_attempt=1, request_id="r")
    said = MeetingResearch((), runs, nothing, nothing).judged(asked)
    return None if said is None else json.loads(said)


@pytest.mark.parametrize("state", [one for one in JobState if one.done])
@pytest.mark.parametrize("before", ["", "settled:"])
def test_an_accepted_answer_is_told_as_accepted(state: JobState, before: str) -> None:
    """Also when the process died after the write, and the next one only saw how it ended."""
    told = result(f"{before}{state.value}")
    assert told is not None and told["result"] == "accepted"


@pytest.mark.parametrize(
    "outcome", ["brief", "refused_by_handoff", "settled:missed", "interrupted"]
)
def test_any_other_end_is_told_as_refused(outcome: str) -> None:
    told = result(outcome)
    assert told is not None and (told["result"], told["reasons"]) == ("refused", ["why"])


def test_nothing_is_told_before_it_is_known_or_of_another_attempt() -> None:
    assert result(None) is None and result("verified", attempt=2) is None


def test_a_reason_has_no_sentence_in_it() -> None:
    assert _told("text_names_an_id:section-1.1") == "text_names_an_id:section-1.1"
    code, _, name = _told("no_source:The crane is late.").partition(":")
    assert code == "no_source" and name.startswith("text-") and len(name) == 17
    assert "x" not in _told("no_source:" + "x" * 101).removeprefix("no_source:text-")
