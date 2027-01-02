"""The earlier action list as the notebook's first register. Every action is fictional."""

from __future__ import annotations

import importlib.util
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.domain.reports import daily_qualification
from my_pa.domain.reports.daily_accountability import (
    AccountabilityError,
    read_register,
    register_document,
)
from my_pa.domain.reports.daily_brief import canonical, next_day, notebook_of
from my_pa.domain.reports.daily_brief_markdown import OWN_WORDING, compose
from my_pa.domain.reports.daily_carry_over import carry_over
from my_pa.domain.reports.daily_notebook_check import check_findings
from my_pa.domain.reports.daily_qualification import Disposition, decide
from tests.daily_accountability_fixtures import DAY, OWNER, full_day
from tests.daily_qualification_fixtures import AMENDMENT, OVERLAY, notebook_day, sha
from tests.meeting_notebook_fixtures import notebook_pdf

PROJECTS: Final = {"ent_harbor": "Harbor Hall"}
AS_OF: Final = "2027-02-08T09:10:00+00:00"


def source(**given: Any) -> dict[str, Any]:  # noqa: ANN401
    base = {
        "at": "2027-02-03T15:00:00+00:00",
        "href": "https://example.invalid/m/1",
        "locator": "second paragraph",
        "reference": "Mail from Lee Arden",
        "sha256": "b" * 64,
        "type": "email",
        "version": {"text_snapshot_id": "isnp_0123456789abcdef01", "text_record_ordinal": 0},
    }
    return base | given


def action(name: str, **given: Any) -> dict[str, Any]:  # noqa: ANN401
    base: dict[str, Any] = {
        "action_id": name,
        "candidate_kind": "commitment",
        "closure_evidence": None,
        "current_disposition": "No change found.",
        "current_prior_status": "open",
        "due_date": None,
        "first_identified": "2027-01-12",
        "first_reported": "2027-01-13",
        "history": [{"date": "2027-01-13", "change": "Reported first."}],
        "last_checked_at": AS_OF,
        "last_meaningful_progress": None,
        "last_reported": "2027-02-08",
        "last_verified_at": None,
        "latest_evidence": [source()],
        "native_refs": ["cmsg_0123456789abcdef01"],
        "owner_as_reported_or_proposed": "Dana Reyes",
        "ownership_verification": "not verified",
        "priority": "P2",
        "project_id": "ent_harbor",
        "required_action": f"Settle {name}.",
        "status": "assigned",
        "timing_as_reported_or_recommended": None,
        "verification_gap": None,
    }
    return base | given


def listed(*actions: dict[str, Any], **given: Any) -> dict[str, Any]:  # noqa: ANN401
    base: dict[str, Any] = {
        "actions": list(actions),
        "as_of": AS_OF,
        "last_successful_run": "RUN-1",
        "next_action_number": 19,
        "pending_run": None,
        "project_scope": ["ent_harbor"],
        "register_key": "main",
        "schema_version": "1.0",
        "source": "producer",
        "state": "current",
    }
    return base | given


def over(*actions: dict[str, Any], **given: Any) -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: ANN401
    return carry_over(listed(*actions, **given), day=DAY, owner=OWNER, projects=PROJECTS)


def one(**given: Any) -> tuple[dict[str, Any], dict[str, Any]]:  # noqa: ANN401
    register, said = over(action("EB-001", **given))
    return register["items"][0], said["actions"]["EB-001"]


def test_every_action_keeps_its_id_and_says_what_it_lacked() -> None:
    register, said = over(action("EB-001"), action("EB-007", status="waiting"))
    assert register["operating_date"] == "2027-02-08"
    assert [made["id"] for made in register["items"]] == ["EB-001", "EB-007"]
    assert (said["count"], said["states"]) == (2, {"open": 1, "waiting": 1})
    # New ids go on after the earlier ones.
    assert (said["next_action_number"], said["run_was_pending"]) == (19, False)
    made = register["items"][0]
    assert made["project"] == "Harbor Hall"
    assert made["done_when"] == "Not stated in the earlier action list."
    assert (made["accountable"], made["owner_basis"]) == ("Dana Reyes", "unverified")
    evidence = made["evidence"][0]
    assert evidence["text"] == (
        "Earlier action list, February 8, 2027: "
        "email, Mail from Lee Arden, second paragraph, of February 3, 2027"
    )
    assert (evidence["basis"], evidence["available_at"]) == ("earlier_list", AS_OF)
    assert [step["day"] for step in made["history"]] == ["2027-02-08"]
    assert said["actions"]["EB-001"]["not_stated"] == [
        "history_left_in_the_list",
        "owner_not_verified",
    ]
    assert len(said["actions"]["EB-001"]["earlier_sha256"]) == 64


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("identified", "open"),
        ("assigned", "open"),
        ("in_progress", "open"),
        ("In progress", "open"),
        ("waiting", "waiting"),
        ("blocked", "blocked"),
        ("pending_verification", "unclear"),
    ],
)
def test_each_status_of_the_earlier_list(status: str, state: str) -> None:
    made, said = one(status=status)
    assert (made["state"], made["closure"], said["is"]) == (state, None, state)


def test_a_closed_one_stays_closed_and_says_that_its_kind_of_proof_is_unknown() -> None:
    made, said = one(status="closed", closure_evidence="Signed copy of Feb. 1.")
    assert made["closure"] == {"proof": "earlier_list", "evidence": "Signed copy of Feb. 1."}
    assert "kind_of_proof_not_stated" in said["not_stated"]
    register, _ = over(
        action("EB-001", status="superseded", closure_evidence="Replaced by EB-004."),
        action("EB-004"),
    )
    made = register["items"][0]
    assert made["closure"] == {"proof": "superseded", "evidence": "Replaced by EB-004."}


def test_closed_without_a_proof_is_looked_at_again() -> None:
    made, said = one(status="closed")
    assert (made["state"], made["closure"]) == ("unclear", None)
    assert "The earlier action list calls it closed and gives no proof." in made["facts"]
    assert (said["was"], said["is"]) == ("closed", "unclear")
    assert "closed_without_proof" in said["not_stated"]


@pytest.mark.parametrize(
    "proof",
    [
        "No closure evidence found.",
        "none",
        "N/A",
        "Not yet confirmed by Lee Arden",
        "Closure proof is still outstanding",
        ["Pending", "Could not verify"],
        [source(type="note", reference="No record found", locator=None)],
    ],
)
def test_a_proof_that_says_there_is_none_closes_nothing(proof: object) -> None:
    made, said = one(status="closed", closure_evidence=proof)
    assert (made["state"], made["closure"]) == ("unclear", None)
    assert "closed_without_proof" in said["not_stated"]
    assert any(fact.startswith("Proof in the earlier list: ") for fact in made["facts"])
    assert any("seems to say that there is none" in fact for fact in made["facts"])
    # Beside a real one it takes nothing away.
    several = [*(proof if isinstance(proof, list) else [proof]), "Signed copy of Feb. 1."]
    assert one(status="closed", closure_evidence=several)[0]["state"] == "closed"


@pytest.mark.parametrize(
    "proof", ["Signed copy of Feb. 1.", "Lee Arden confirmed it.", "Notice of closure, page 2"]
)
def test_a_plain_proof_still_closes(proof: str) -> None:
    assert one(status="closed", closure_evidence=proof)[0]["state"] == "closed"


def test_a_date_is_never_called_promised() -> None:
    made, said = one(due_date="2027-02-01", timing_as_reported_or_recommended="Recommended")
    assert (made["due"]["day"], made["due"]["kind"]) == ("2027-02-01", "target")
    assert made["due"]["evidence"].endswith("does not say who set this date. Recommended")
    assert "date_basis_not_stated" in said["not_stated"]
    # Late in the evening in UTC is still the day before in New York.
    assert one(due_date="2027-02-02T02:00:00+00:00")[0]["due"]["day"] == "2027-02-01"
    made, said = one(due_date="after the pour")
    assert made["due"] is None
    assert "Date in the earlier list: after the pour" in made["facts"]
    assert "date_not_readable" in said["not_stated"]
    made, said = one(timing_as_reported_or_recommended="next week")
    assert made["due"] is None
    assert "Timing in the earlier list: next week" in made["facts"]


@pytest.mark.parametrize(
    ("owner", "proven", "status", "kind"),
    [
        (OWNER, "verified", "assigned", "personal_action"),
        (OWNER, "not verified", "assigned", "personal_action"),
        (f"{OWNER.split()[0]} / Dana Reyes", "not verified", "waiting", "personal_action"),
        (f"Dana Reyes, {OWNER.split()[0]}y", "not verified", "assigned", "team_action"),
        (f"{OWNER.split()[0]} Lindqvist", "not verified", "assigned", "team_action"),
        (f"Lee / {OWNER}", "not verified", "assigned", "personal_action"),
        (f"{OWNER.split()[0]} and Lee", "not verified", "assigned", "personal_action"),
        ("Dana Reyes", "verified", "assigned", "team_action"),
        ("Dana Reyes", "verified", "waiting", "external_wait"),
        ("Dana Reyes", "unverified", "waiting", "external_wait"),
        (None, "verified", "assigned", "verification"),
    ],
)
def test_whose_it_is_follows_the_list_and_stays_unverified(
    owner: str | None, proven: str, status: str, kind: str
) -> None:
    made, said = one(
        owner_as_reported_or_proposed=owner, ownership_verification=proven, status=status
    )
    assert made["kind"] == kind
    assert ("owner_not_stated" in said["not_stated"]) is (owner is None)
    assert (made["owner_basis"] == "unknown") is (owner is None)
    assert (made["owner_basis"] == "verified") is (owner is not None and proven == "verified")


def test_what_is_still_open_is_shown_until_it_is_settled() -> None:
    made, _ = one(priority="P1", timing_as_reported_or_recommended="before the pour.")
    assert made["act_today"] == {
        "why": "Open on Feb 8 under Dana Reyes; not checked since. Timing then: before the pour.",
        "evidence": "Earlier action list, February 8, 2027",
        "verify": True,
    }
    assert one(priority=None, owner_as_reported_or_proposed=None)[0]["act_today"]["why"] == (
        "Open on Feb 8 without an owner; not checked since."
    )
    assert one(priority="P2")[0]["act_today"]["verify"] is True  # nothing open is hidden
    assert (
        one(priority="P1", status="closed", closure_evidence="Signed copy.")[0]["act_today"] is None
    )
    # Called closed without a proof: somebody has to look.
    assert (
        one(priority="P1", status="closed", closure_evidence=None)[0]["act_today"]["verify"] is True
    )


def test_when_my_pa_stored_the_list_is_when_it_was_known() -> None:
    def stored(moment: datetime) -> dict[str, Any]:
        return carry_over(
            listed(action("EB-001"), as_of="2027-02-08"),
            day=DAY,
            owner=OWNER,
            projects=PROJECTS,
            recorded_at=moment,
        )[0]

    made = stored(datetime(2027, 2, 8, 14, 16, tzinfo=UTC))["items"][0]
    assert made["evidence"][0]["available_at"] == "2027-02-08T14:16:00+00:00"
    for wrong in (datetime(2027, 2, 8, 14, 16), datetime(2027, 2, 7, 14, tzinfo=UTC)):
        with pytest.raises(AccountabilityError, match="recorded_at_another_time"):
            stored(wrong)


def test_a_long_action_is_shortened_as_a_title_and_kept_in_full() -> None:
    long = "Send the sealed calculation. " + " ".join(f"Part {n} follows." for n in range(90))
    made, said = one(required_action=long)
    assert made["title"] == "Send the sealed calculation"
    assert "title_shortened" in said["not_stated"]
    kept = [fact.partition(": ")[2] for fact in made["facts"] if "full" in fact or "Cont" in fact]
    assert "".join(kept).replace(" ", "") == long.replace(" ", "")
    made, _ = one(required_action="word " * 60)
    assert len(made["title"]) <= 144


def test_ids_and_marks_do_not_reach_the_reader() -> None:
    made, _ = one(
        required_action="**Sign** `the` [cmsg_0123456789abcdef01 | rider] \\ now",
        latest_evidence=[source(reference="a" * 64)],
        verification_gap="See cmsg_0123456789abcdef01",
    )
    said = json.dumps([made["title"], made["evidence"], made["facts"]])
    assert made["title"] == "Sign 'the' (rider) / now"
    assert "cmsg" not in said and "aaaa" not in said


def test_the_forms_that_the_live_list_has() -> None:
    """Each form of its published structure profile; the words are made up."""
    step = {
        "date": "2027-02-01",
        "event": "Rechecked",
        "old_status": "identified",
        "new_status": "waiting",
        "reason": "Lee answered.",
        "coverage_gap": "Drawings not read.",
        "evidence": [source(), source(version=3, status="read", transcript_sha256="c" * 64)],
    }
    old = action(
        "EB-004",
        candidate_kind="pilot_prior_action",
        history=[step, step | {"date": "2027-02-02", "evidence": source(version="v2")}],
        last_meaningful_progress="2027-02-01",
        latest_evidence=[source(at="2027-02-05"), source(at="2027-02-02", locator="row 4")],
        native_refs=[],
        related_action_ids=["EB-001", "EB-002"],
    )
    for name in ("timing_as_reported_or_recommended", "current_prior_status", "verification_gap"):
        del old[name]  # some actions lack them
    register, _ = over(old, as_of="2027-02-08", pending_run={}, project_scope={}, state="ANY")
    made = register["items"][0]
    # The latest stands last, which is the one that the page shows.
    assert [one["text"].rpartition("of ")[2] for one in made["evidence"]] == [
        "February 2, 2027",
        "February 5, 2027",
    ]
    assert {one["available_at"] for one in made["evidence"]} == {None}
    assert "Last progress: February 1, 2027" in made["facts"]
    assert "Related in the earlier list: EB-001, EB-002" in made["facts"]
    assert list(made["history"]) == [
        {
            "day": "2027-02-08",
            "said": "Carried over from the earlier action list. "
            "Its history there: 2 steps, February 1, 2027 to February 2, 2027.",
        }
    ]
    many = [source(at=f"2027-02-0{n}", locator=f"row {n}") for n in range(1, 6)]
    made, said = one(latest_evidence=many)
    assert [each["text"][-16:] for each in made["evidence"]] == [
        f"February {n}, 2027" for n in (3, 4, 5)
    ]
    assert "2 older sources in the earlier list." in made["facts"]
    assert "earlier_sources_left_in_the_list" in said["not_stated"]


def test_an_email_that_the_earlier_list_cites_well_keeps_its_words() -> None:
    cited = "Email from Lee Arden at 10:00 AM on 02/03/2027 with subject Steel"
    made, _ = one(latest_evidence=[source(reference=cited, locator=None)])
    assert [each["text"] for each in made["evidence"]] == [
        f"Earlier action list, February 8, 2027: {cited}"
    ]


def test_what_a_closing_covers_and_what_replaced_it() -> None:
    made, _ = one(
        status="closed", closure_evidence=[source()], closure_scope="Only the first shipment."
    )
    assert made["closure"]["evidence"].startswith("email, Mail from Lee Arden")
    assert "What its closing covers: Only the first shipment." in made["facts"]
    given = {"supersession": {"by": ["EB-004"], "reason": "Same drawing."}}
    register, _ = over(
        action("EB-001", status="superseded", closure_evidence=[source()], **given),
        action("EB-004"),
    )
    made = register["items"][0]
    assert made["closure"] == {
        "proof": "superseded",
        "evidence": "by: EB-004; reason: Same drawing.",
    }
    made, _ = one(**given)
    assert "Replacement in the earlier list: by: EB-004; reason: Same drawing." in made["facts"]


def test_an_id_of_any_kind_leaves_no_trace() -> None:
    number = "0123456789abcdef" * 2
    made, _ = one(
        latest_evidence=[
            source(type="project_report", reference=f"prser_{number}", locator="RFI 7")
        ],
        verification_gap=f"See prser_{number} again.",
    )
    assert number not in json.dumps(made) and "prser" not in json.dumps(made)
    assert made["evidence"][0]["text"].endswith("project report, RFI 7, of February 3, 2027")


def test_a_replacement_with_sources_of_its_own_is_carried_over() -> None:
    # The form of the real list: the successor's id under its own name, and nested sources.
    def given(**told: Any) -> dict[str, Any]:  # noqa: ANN401
        return {
            "status": "superseded",
            "supersession": {
                "successor_action_id": "EB-004",
                "reason": "The owner chose otherwise.",
                "evidence": [source(**told)],
            },
        }

    register, said = over(action("EB-001", **given()), action("EB-004"))
    made = register["items"][0]
    assert (made["state"], made["closure"]["proof"]) == ("closed", "superseded")
    told = made["closure"]["evidence"]
    assert "successor action id: EB-004" in told and "The owner chose otherwise." in told
    assert "sources: email, Mail from Lee Arden" in told
    assert "isnp_" not in json.dumps(register) and "example.invalid" not in json.dumps(register)
    lack = "supersession_source_without_words"
    assert lack not in said["actions"]["EB-001"]["not_stated"]
    bare = given(reference=None, locator=None, type=None, at=None)
    _, said = over(action("EB-001", **bare), action("EB-004"))
    assert lack in said["actions"]["EB-001"]["not_stated"]
    both = given()
    both["supersession"]["sources"] = "Minutes of the meeting."
    register, _ = over(action("EB-001", **both), action("EB-004"))
    told = register["items"][0]["closure"]["evidence"]
    assert "sources: Minutes of the meeting." in told
    assert "sources of its evidence: email, Mail from Lee Arden" in told


@pytest.mark.parametrize(
    "told",
    [
        {},
        {"supersession": {"reason": "Same drawing."}},
        {"supersession": {"by": ["EB-099"]}},  # not in the list
        {"supersession": {"by": ["EB-0040"]}},
        {"supersession": {"supersedes": "EB-004"}},  # the other way round
        {"supersession": "Supersedes EB-004."},
        {"supersession": {"by": "EB-001"}},  # itself
        {"supersession": {"by": "EB-002"}},  # two that name each other
        {"related_action_ids": ["EB-004"]},
        {"closure_evidence": "Mail about EB-004."},
        # S3: the other way round, the opposite, or a part of another id.
        {"supersession": "Supersedes EB-099 and EB-004"},
        {"supersession": "Replaces: EB-004"},
        {"supersession": "EB-004 was merged into this one"},
        {"supersession": {"merged_from": ["EB-004"]}},
        {"supersession": {"absorbed": "EB-004"}},
        {"supersession": {"replaced": "EB-004"}},
        {"supersession": {"superseded_ids": ["EB-004"]}},
        {"supersession": "Not replaced by EB-004; it stays open."},
        {"supersession": "It isn't superseded by EB-004."},
        {"supersession": "No replacement; compare EB-004"},
        {"supersession": {"by": "not EB-004"}},
        {"supersession": {"by": "EB-004.1"}},
        {"supersession": "Replaced by EB-004.1"},
        {"supersession": "Replaced by EB-0041"},
        {"closure_evidence": "Not superseded by EB-004."},
    ],
)
def test_r6a_superseded_by_nothing_in_the_list_is_looked_at_again(told: dict[str, Any]) -> None:
    register, said = over(
        action("EB-001", status="superseded", **told),
        action("EB-002", status="superseded", supersession={"by": "EB-001"}),
        action("EB-004"),
    )
    made = register["items"][0]
    assert (made["state"], made["closure"]) == ("unclear", None)
    assert any("calls it superseded and names no" in fact for fact in made["facts"])
    lacked = said["actions"]["EB-001"]
    assert (lacked["was"], lacked["is"]) == ("superseded", "unclear")
    assert "superseded_without_a_replacement" in lacked["not_stated"]


@pytest.mark.parametrize(
    "told",
    [
        {"supersession": {"by": "EB-004"}},
        {"supersession": {"Superseded by": ["EB-004"]}},
        {"supersession": {"replaced_by": "EB-004 and EB-005"}},
        {"supersession": {"reason": "It was replaced by EB-004."}},
        {"supersession": "The old one is not needed. Superseded by action EB-004, same drawing."},
        {"closure_evidence": [source(reference="Log: superseded by EB-004")]},
    ],
)
def test_s3_a_replacement_named_outright_closes(told: dict[str, Any]) -> None:
    register, said = over(
        action("EB-001", status="superseded", **told), action("EB-004"), action("EB-005")
    )
    assert register["items"][0]["state"] == "closed"
    assert "superseded_without_a_replacement" not in said["actions"]["EB-001"]["not_stated"]


def test_r6a_a_chain_of_replacements_that_ends_in_an_action_is_closed() -> None:
    register, _ = over(
        action("EB-001", status="superseded", supersession={"by": "EB-002"}),
        action("EB-002", status="superseded", supersession="Replaced by EB-004."),
        action("EB-004"),
    )
    assert [one["state"] for one in register["items"]] == ["closed", "closed", "open"]


def test_r6b_whatever_is_shortened_or_left_behind_is_named() -> None:
    long = "word " * 200
    owners = (
        "Dana Reyes of Reyes Marine Works; Kim Sato of Sato Steel Erection; Lee Arden of Harbor"
    )
    made, said = one(
        status="closed",
        owner_as_reported_or_proposed=owners,
        latest_evidence=[source(reference=long), source(type=None, reference="a" * 64, locator="")],
        verification_gap=long,
        closure_evidence=long,
        supersession=long,
        timing_as_reported_or_recommended=long,
    )
    names = ("closure_evidence", "latest_evidence", "owner", "supersession", "timing")
    lacks = {f"{name}_shortened" for name in names} | {"verification_gap_left_in_the_list"}
    assert lacks <= set(said["not_stated"])
    assert f"Owner in the earlier list: {owners}" in made["facts"]
    assert not {one for one in one_plain()["not_stated"] if "shortened" in one}
    # What the register has no field for is named as well.
    assert said["not_carried"] == [
        "current_prior_status",
        "first_identified",
        "first_reported",
        "last_checked_at",
        "last_reported",
        "native_refs",
    ]
    _, said = one(latest_evidence=[source(), {"sha256": "b" * 64}])
    assert "latest_evidence_without_words" in said["not_stated"]
    _, said = one(history=[{"date": "2027-01-13", "event": "Seen", "evidence": [{"version": 2}]}])
    assert "history_source_without_words" in said["not_stated"]


def one_plain() -> dict[str, Any]:
    plain: dict[str, Any] = one()[1]
    return plain


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ({"due_date": "after the pour"}, "Its date in that list: after the pour"),
        (
            {"timing_as_reported_or_recommended": "promised by 5 p.m. February 9"},
            "Its date in that list: promised by 5 p.m. February 9",
        ),
    ],
)
def test_r6c_words_for_a_date_stand_on_the_page_with_the_action(
    given: dict[str, Any], shown: str
) -> None:
    register, _ = over(action("EB-001", latest_evidence=[source(), source(at=AS_OF)], **given))
    said, _ = _next_page(register)
    assert shown in said


def _next_page(register: dict[str, Any]) -> tuple[str, Any]:
    prior = read_register(json.loads(canonical(register)))
    found = full_day()
    found["proposals"] = [one for one in found["proposals"] if one["id"] != "HB-SIGN"]
    found["inventory"] = [one for one in found["inventory"] if one["obligation"] != "HB-SIGN"]
    _, plan = next_day(
        DAY, found, prior=register_document(prior), feedback=[], measure=notebook_pdf().measure
    )
    return json.dumps(plan.projection, ensure_ascii=False), plan


def test_r6d_an_own_action_past_its_date_is_not_called_not_for_today() -> None:
    mine = {"owner_as_reported_or_proposed": OWNER, "ownership_verification": "verified"}
    timing = "timing_as_reported_or_recommended"
    register, _ = over(
        action("EB-001", due_date="2027-02-01", **mine),
        action("EB-002", **mine, **{timing: "promised by 5 p.m. February 9"}),
        action("EB-003", due_date="2027-04-01", **mine),
    )
    said, plan = _next_page(register)
    assert {plan.tiers[name] for name in ("EB-001", "EB-002", "EB-003")} == {1}
    for item in register["items"]:
        item["act_today"] = None  # once somebody looked and left it open
    said, plan = _next_page(register)
    past = sorted(plan.numbers[name] for name in ("EB-001", "EB-002"))
    later = re.search(r"(\d+) more open actions?, date not confirmed: Nos\. ([^,]+), (\d+),", said)
    assert later is not None and int(later[1]) == 2
    assert [int(later[2]), int(later[3])] == past
    rest = re.search(r"more open actions?, not for today: Nos?\. ([^i]+), in", said)
    assert rest is not None and str(plan.numbers["EB-003"]) in rest[1]
    assert not {str(number) for number in past} & set(re.findall(r"\d+", rest[1]))


def test_the_history_is_counted_and_an_undated_step_kept() -> None:
    steps = [
        {"at": "2027-02-02T14:00:00+00:00", "field": "status", "change": {"old": "x", "new": "y"}},
        {"date": "2027-01-20", "note": "Asked again."},
        {"note": "Undated remark."},
        "A plain line.",
        {"date": "2027-01-21"},
    ]
    long = {"date": "2027-01-19", "event": "word " * 200}
    assert "history_step_shortened" in one(history=[long])[1]["not_stated"]
    made, said = one(history=steps)
    assert [step["day"] for step in made["history"]] == ["2027-02-08"]
    assert made["history"][0]["said"].endswith("2 steps, January 20, 2027 to February 2, 2027.")
    assert "Earlier, without a date: note: Undated remark." in made["facts"]
    assert "Earlier, without a date: A plain line." in made["facts"]
    assert {"history_step_without_a_date", "history_step_without_words"} <= set(said["not_stated"])


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda old: old.update(schema_version="2.0"), "another_action_list"),
        (lambda old: old.pop("state"), "another_action_list"),
        (lambda old: old.update(more=1), "another_action_list"),
        (lambda old: old.update(actions={}), "another_action_list"),
        (lambda old: old.update(as_of="yesterday"), "list_without_its_day"),
        (lambda old: old.update(as_of="2027-02-08T09:10:00"), "list_without_its_day"),
        (lambda old: old.update(as_of="2027-02-09"), "list_not_of_an_earlier_day"),
        (lambda old: old["actions"].append(action("EB-001")), "action_named_twice"),
        (lambda old: old["actions"].append("EB-002"), "action_without_an_id"),
        (lambda old: old["actions"][0].update(action_id=" "), "action_without_an_id"),
        (lambda old: old["actions"][0].update(workstream="x"), "action_fields"),
        (lambda old: old["actions"][0].pop("status"), "action_fields"),
        (lambda old: old["actions"][0].update(status="done"), "status_not_known"),
        (lambda old: old["actions"][0].update(status=None), "status_not_known"),
        (lambda old: old["actions"][0].update(candidate_kind="idea"), "candidate_kind_not_known"),
        (lambda old: old["actions"][0].update(project_id="ent_other"), "project_without_a_name"),
        (lambda old: old["actions"][0].update(required_action=" - "), "action_without_words"),
        (lambda old: old["actions"][0].update(latest_evidence=[{"a": {"b": 1}}]), "source_fields"),
        (lambda old: old["actions"][0].update(verification_gap={"a": {"b": 1}}), "form_not_known"),
        (lambda old: old["actions"][0].update(latest_evidence=True), "form_not_known"),
    ],
)
def test_one_that_cannot_be_carried_over_stops_the_list(
    change: Callable[[dict[str, Any]], object], code: str
) -> None:
    old = listed(action("EB-001"))
    change(old)
    with pytest.raises(AccountabilityError) as refused:
        carry_over(old, day=DAY, owner=OWNER, projects=PROJECTS)
    assert refused.value.code == code


def test_the_first_day_starts_from_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Carried ones are shown as not checked, one is checked and one closed; none is lost."""
    monkeypatch.setattr(daily_qualification, "OVERLAY_SHA256", sha(OVERLAY))
    monkeypatch.setattr(daily_qualification, "AMENDMENT_SHA256", sha(AMENDMENT))
    register, _ = over(
        action("HB-SIGN", required_action="Sign the resubmittal."),
        action("EB-002", due_date="2027-01-05", status="blocked", priority="P1"),
        action("EB-003", status="closed", closure_evidence="Signed copy of Feb. 1."),
    )
    found = full_day()
    day = notebook_day(found, limited=False, known=("HB-SIGN",))
    day.earlier, day.prior = register["items"], ["HB-SIGN", "EB-002"]
    unchecked: dict[str, Any] = {
        "id": "EB-002",
        "state": "open_not_checked",
        "proof": None,
        "because": "Not reached.",
    }
    day.carried.append(unchecked)
    case, files = day.build()
    made = decide(case, files)
    assert (made.disposition, made.reasons) == (Disposition.LIMITED, ())
    after, plan = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=made.limitations,
    )
    check_findings(made, found, register_sha256=made.register_sha256)
    kept = {one.id: one for one in after.items}
    assert {"HB-SIGN", "EB-002", "EB-003"} <= set(kept)
    # Weeks past a date that nobody is known to have promised: not called overdue.
    assert plan.tiers["EB-002"] == 1  # shown all the same, as something to verify
    assert "Verify today" in json.dumps(plan.projection["sections"][:2])
    assert kept["EB-002"].change_said == "Not checked again today; carried as it was."
    assert (kept["EB-003"].state, kept["HB-SIGN"].history[0].day) == ("closed", "2027-02-08")
    assert kept["HB-SIGN"].evidence[0].basis == "record"
    waits = "1 earlier open item could not be checked again today; still open."
    assert waits in made.limitations
    said = json.dumps(plan.projection)
    assert "Settle EB-002" in said and "Settle EB-003" not in said
    # The register that this day saves is read again tomorrow.
    again = read_register(json.loads(canonical(register_document(after))))
    assert again.items == after.items


def test_emails_of_the_earlier_list_are_printed_as_they_stand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live list names emails without a sender or a time, and stays open for weeks."""
    monkeypatch.setattr(daily_qualification, "OVERLAY_SHA256", sha(OVERLAY))
    monkeypatch.setattr(daily_qualification, "AMENDMENT_SHA256", sha(AMENDMENT))
    names = ("RE: Slab", "Lee Park, RE: Slab", "Email from Lee, RE: Slab")
    register, _ = over(
        *(action(f"EB-00{n}",
                 latest_evidence=[source(reference=name, locator=None, at="2026-12-26")])
          for n, name in enumerate(names, 2))
    )  # fmt: skip
    found = full_day()
    day = notebook_day(found, limited=False, known=())
    day.earlier, day.prior = register["items"], ["EB-002", "EB-003", "EB-004"]
    day.carried += [{"id": f"EB-00{n}", "state": "open_not_checked", "proof": None,
                     "because": "Not reached."} for n in (2, 3, 4)]  # fmt: skip
    made = decide(*day.build())
    assert made.disposition is Disposition.LIMITED
    after, planned = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=made.limitations,
    )
    # The next day stands on the register that this day saved.
    saved = json.loads(canonical(register_document(after)))
    later = DAY + timedelta(days=1)
    again = full_day() | {"operating_date": later.isoformat(), "proposals": [], "inventory": []}
    again |= {"answers": [], "rechecks": []}
    _, second = next_day(later, again, prior=saved, feedback=[], measure=notebook_pdf().measure)
    for day_, projection in ((DAY, planned.projection), (later, second.projection)):
        composed = compose(projection, day=day_)
        for name in names:
            words = f"Earlier action list, February 8, 2027: email, {name}, of December 26, 2026"
            assert words in composed.body
        assert composed.own_wording == () and OWN_WORDING not in composed.body
        drawn = notebook_of(day_, composed.body, notebook_pdf().measure, limited=True)
        said = [op.text for page in drawn.layout.pages
                for op in page.operations if hasattr(op, "text")]  # fmt: skip
        assert "Slab" in " ".join(said)


@pytest.mark.parametrize("where", ["evidence", "closure"])
def test_no_finding_of_a_day_may_rest_on_the_earlier_list(where: str) -> None:
    found = full_day()
    first = found["proposals"][0]
    if where == "evidence":
        first["evidence"][0]["basis"] = "earlier_list"
    else:
        first |= {
            "state": "closed",
            "closure": {"proof": "earlier_list", "evidence": "It said so."},
        }
    empty = notebook_day(full_day(), limited=False, known=()).register()
    with pytest.raises(AccountabilityError, match="earlier_list_is_no_finding"):
        next_day(DAY, found, prior=empty, feedback=[], measure=notebook_pdf().measure)


def _tool() -> Any:  # noqa: ANN401
    path = Path(__file__).resolve().parents[2] / "scripts" / "daily_brief_producer.py"
    spec = importlib.util.spec_from_file_location("daily_brief_producer", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_tool_writes_both_files_and_names_what_stops_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    names = {"earlier": listed(action("EB-001")), "projects": PROJECTS}
    for name, value in names.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(value))
    out = tmp_path / "out"
    out.mkdir()
    asked = ["carry-over", DAY.isoformat(), "--owner", OWNER, "--out", str(out)]
    asked += [part for name in names for part in (f"--{name}", str(tmp_path / f"{name}.json"))]
    tool = _tool()
    assert tool.main(asked) == 0
    said = json.loads(capsys.readouterr().out)
    assert said == {"actions": 1, "states": {"open": 1}, "list_of": "2027-02-08"}
    register, more = over(action("EB-001"))
    assert (out / "REGISTER.json").read_bytes() == canonical(register)
    assert (out / "CARRY_OVER.json").read_bytes() == canonical(more)
    assert tool.main(asked) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "output_exists"}
    (tmp_path / "projects.json").write_text("{}")
    assert tool.main(asked) == 1
    refused = {"refused": "project_without_a_name", "where": "EB-001"}
    assert json.loads(capsys.readouterr().out) == refused
    (tmp_path / "projects.json").write_text('{"ent_harbor": 3}')
    assert tool.main(asked) == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "projects_unreadable"}
