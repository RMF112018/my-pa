"""MPI-DDEP 08: one gate says whether research about a real Meeting may pass, and how marked."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from my_pa.application.joint_research import DAILY_PIPELINE, Plan, PlanError
from my_pa.application.prep_enrollment import EnrollmentFacts, judge_enrollment
from my_pa.application.real_research import (
    INVENTED,
    MEETING_PIPELINE,
    NOT_APPROVED,
    Gate,
    approval_bytes,
)
from my_pa.bootstrap import prep_logins
from my_pa.domain.meeting.prep_dispatch import PrepDispatchPolicy
from my_pa.domain.meeting.research_record import Kept
from my_pa.infrastructure.database.prep_roles import LOGINS, RIGHTS, role_statements
from tests.ddep_joint.invented import packet
from tests.ddep_joint.packets import request_for
from tests.unit.test_prep_dispatch import RULES

NOW = datetime(2027, 1, 15, 12, tzinfo=UTC)
WRONG = "invented_mark_on_real_data"


def kept(body: bytes) -> Gate:
    return Gate(lambda: Kept(body, "owner", NOW))


APPROVED, NONE = kept(approval_bytes(NOW)), Gate(lambda: None)


@pytest.mark.parametrize(
    ("gate", "mark", "pipeline", "why"),
    [
        (INVENTED, True, MEETING_PIPELINE, None),
        (INVENTED, True, DAILY_PIPELINE, None),
        (INVENTED, False, MEETING_PIPELINE, "not_synthetic"),
        (INVENTED, 1, MEETING_PIPELINE, "not_synthetic"),
        (APPROVED, False, MEETING_PIPELINE, None),
        (APPROVED, False, DAILY_PIPELINE, NOT_APPROVED),
        (APPROVED, True, MEETING_PIPELINE, WRONG),
        (APPROVED, 0, MEETING_PIPELINE, WRONG),
        (APPROVED, None, MEETING_PIPELINE, WRONG),
        (NONE, False, MEETING_PIPELINE, NOT_APPROVED),
        (NONE, True, MEETING_PIPELINE, WRONG),
    ],
)
def test_the_mark_and_the_approval_decide(
    gate: Gate, mark: object, pipeline: str, why: str | None
) -> None:
    assert gate.fault(mark, pipeline) == why


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"{}",
        b'"real-research-approval-v1"',
        json.dumps({"schema": "real-research-approval-v1"}).encode(),
        json.dumps({"schema": "real-research-approval-v1", "statement": "Everything."}).encode(),
        approval_bytes(NOW).replace(b"approval-v1", b"approval-v2"),
    ],
)
def test_other_words_are_no_approval(body: bytes) -> None:
    assert kept(body).fault(False, MEETING_PIPELINE) == NOT_APPROVED


def test_the_store_is_asked_each_time_and_two_approvals_are_two_records() -> None:
    there: list[Kept | None] = [Kept(approval_bytes(NOW), "owner", NOW), None]
    gate = Gate(lambda: there.pop(0))
    assert [gate.fault(False, MEETING_PIPELINE) for _ in range(2)] == [None, NOT_APPROVED]
    assert approval_bytes(NOW) != approval_bytes(NOW + timedelta(microseconds=1))


def test_what_belongs_to_a_request_carries_its_mark(tmp_path: Path) -> None:
    request = request_for(packet(tmp_path / "p"))
    with pytest.raises(PlanError, match=WRONG):
        Plan.freeze(request, APPROVED)
    request["synthetic"] = False
    with pytest.raises(PlanError, match="not_synthetic"):
        Plan.freeze(request)
    plan = Plan.freeze(request, APPROVED)
    assert plan.marks({"synthetic": False})
    assert not plan.marks({"synthetic": True}) and not plan.marks({"synthetic": 0})


def test_a_series_is_not_owned_without_the_approval() -> None:
    facts = EnrollmentFacts(
        "mser_synthetic0001", True, RULES, PrepDispatchPolicy(), (), None, None, {}, timedelta(1)
    )
    assert NOT_APPROVED not in judge_enrollment(facts, NOW)
    assert NOT_APPROVED in judge_enrollment(replace(facts, approval_fault=NOT_APPROVED), NOW)


def test_the_statements_name_four_logins_and_give_the_worker_no_record() -> None:
    said = role_statements("prn_synthetic0001")
    joined = "\n".join(said)
    assert all(
        joined.count(f'CREATE ROLE "{name}" LOGIN NOSUPERUSER') == 1 for name in LOGINS.values()
    )
    assert "PASSWORD" not in joined and "SUPERUSER" not in joined.replace("NOSUPERUSER", "")
    assert "ALL TABLES" not in "".join(one for one in said if one.startswith("GRANT"))
    assert "DEFAULT PRIVILEGES" not in joined
    for name in LOGINS.values():  # what it had beside this goes first
        (taken,) = [n for n, one in enumerate(said) if one.startswith("REVOKE ALL") and name in one]
        given = [n for n, one in enumerate(said) if " ON knowledge." in one and name in one]
        assert given and taken < min(given)


def test_the_statements_are_printed_as_one_transaction(capsys: pytest.CaptureFixture[str]) -> None:
    assert prep_logins.main(["roles"]) == 0
    lines = capsys.readouterr().out.strip().split(";\n")
    assert (lines[0], lines[-1]) == ("BEGIN", "COMMIT;")
    assert sum(one.startswith("GRANT") for one in lines) > 10


def test_each_login_may_do_what_its_part_needs_and_no_more() -> None:
    may = {part: {right: set(of) for right, of in rights} for part, rights in RIGHTS.items()}
    records = {"research_records", "research_role_members"}
    for part in ("owner", "controller", "reader"):
        assert may[part].keys() == {"SELECT", "INSERT"}
        assert may[part]["INSERT"] == {"research_records"}
    assert may["owner"]["SELECT"] == records
    worker = may["worker"]
    assert not records & (worker["INSERT"] | worker["UPDATE"] | worker["DELETE"])
    assert worker["DELETE"] == {"notebook_upload_attempts", "prep_commit_locks"}
    # What is a record of its time is only added.
    assert not worker["UPDATE"] & {
        "meeting_history", "meeting_prep_versions", "prep_research_returns", "prep_write_receipts",
        "record_events",
    }  # fmt: skip
    for rights in may.values():
        for name in set().union(*rights.values()):
            assert not any(word in name for word in ("client", "credential", "token", "oauth"))


@pytest.mark.parametrize(
    ("principal", "logins"),
    [
        ("x'; DROP", None),
        ("", None),
        ("prn_1", {**LOGINS, "owner": 'a"b'}),
        ("prn_1", {"owner": "only_one"}),
    ],
)
def test_no_other_word_gets_into_a_statement(principal: str, logins: dict[str, str] | None) -> None:
    with pytest.raises(ValueError, match=r"principal|plain login"):
        role_statements(principal, logins)
