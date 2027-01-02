"""MPI-DDEP 07 T01 and T09: what the switches need, and who is enrolled. Nothing is composed."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from pydantic import ValidationError

from my_pa.bootstrap.prep_notebooks import _provider
from my_pa.bootstrap.prep_watch import _parts
from my_pa.bootstrap.settings import Settings
from my_pa.domain.meeting.prep_roster import Disposition, EligibilityRules
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlEditionStore
from tests.ddep_joint.service import service_settings
from tests.unit.test_prep_dispatch import FRIDAY_NOON, RULES, World, meeting

FERN = "mser_synthetic0001"
URL = "postgresql+psycopg://nobody@localhost/my_pa_none"


@pytest.mark.parametrize(
    "missing",
    [
        {"prep_dispatch_exclusions": ""},
        {"prep_enrolled_series_ids": ""},
        {"prep_dispatch_enabled": False},
        {"notebook_editions_attempts_dir": ""},
        {"notebook_editions_attempts_dir": "attempts"},
        {"notebook_editions_attempts_dir": "/a/../b"},
        {"notebook_editions_attempts_store_id": ""},
        {"notebook_editions_folder": ""},
        {"notebook_editions_folder_id": ""},
        {"meeting_notebooks_rmapi_config": ""},
        {"meeting_notebooks_workspace_id": "elsewhere"},
    ],
)
def test_t01_a_switch_that_lacks_something_refuses_the_settings(
    tmp_path: Path, missing: dict[str, object]
) -> None:
    assert service_settings(URL, tmp_path, FERN).notebook_editions_enabled
    with pytest.raises(ValidationError) as refused:
        service_settings(URL, tmp_path, FERN, **missing)
    named = next(iter(missing)).upper()
    assert named in str(refused.value) or "MY_PA_PREP_ENROLLED_SERIES_IDS" in str(refused.value)


def test_the_standup_may_be_prepared_like_every_series(tmp_path: Path) -> None:
    said = service_settings(URL, tmp_path, FERN, meeting_notebooks_standup_series_id=FERN)
    assert said.prep_enrolled_series() == {FERN} and not said.prep_enrolls_all


def test_all_series_are_wished_for_with_one_word(tmp_path: Path) -> None:
    said = service_settings(URL, tmp_path, "all", meeting_notebooks_standup_series_id=FERN)
    assert said.prep_enrolls_all and said.prep_enrolled_series() == frozenset()
    for wrong in ("ALL", "all," + FERN, "*"):
        with pytest.raises(ValidationError, match="MY_PA_PREP_ENROLLED_SERIES_IDS"):
            service_settings(URL, tmp_path, wrong)


def test_all_series_need_to_know_which_one_is_the_standup(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID"):
        service_settings(URL, tmp_path, "all")
    with pytest.raises(ValidationError, match="MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID"):
        service_settings(URL, tmp_path, "all", prep_dispatch_enabled=False)


def test_the_folder_of_the_logins_is_an_absolute_path(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="MY_PA_PREP_RESEARCH_LOGINS_DIR"):
        service_settings(URL, tmp_path, FERN, prep_research_logins_dir="logins")
    said = service_settings(URL, tmp_path, FERN, prep_research_logins_dir="/run/synthetic")
    assert "/run/synthetic" not in repr(said)


EXCHANGE: dict[str, object] = {
    "research_exchange_enabled": True, "research_exchange_folder": "Synthetic/Exchange",
    "prep_wake_enabled": True, "prep_wake_host": "mail.invalid",
    "prep_wake_sender": "sender@mail.invalid", "prep_wake_recipient": "recipient@mail.invalid",
    "prep_wake_password_file": "/nonexistent/synthetic-password",
}  # fmt: skip


@pytest.mark.parametrize(
    "missing",
    [
        {"prep_wake_enabled": False},
        {"research_exchange_folder": ""},
        {"research_exchange_folder": "/absolute"},
        {"research_exchange_folder": "a/../b"},
    ],
)
def test_the_research_exchange_needs_the_wake_email_and_a_folder(
    tmp_path: Path, missing: dict[str, object]
) -> None:
    assert not service_settings(URL, tmp_path, FERN).research_exchange_enabled
    assert service_settings(URL, tmp_path, FERN, **EXCHANGE).research_exchange_enabled
    with pytest.raises(ValidationError, match=next(iter(missing)).upper()):
        service_settings(URL, tmp_path, FERN, **{**EXCHANGE, **missing})


def test_the_folder_of_the_exchange_stands_without_the_switch(tmp_path: Path) -> None:
    """Switched off, what is in it is still erased in time; a wrong one is refused all the same."""
    name = "research_exchange_folder"
    kept = service_settings(URL, tmp_path, FERN, **{name: "Synthetic/Exchange"})
    assert (kept.research_exchange_enabled, kept.research_exchange_folder) == (
        False,
        "Synthetic/Exchange",
    )
    with pytest.raises(ValidationError, match=name.upper()):
        service_settings(URL, tmp_path, FERN, **{name: "a/../b"})


def test_nothing_is_uploaded_until_the_one_upload_rule_is_set(tmp_path: Path) -> None:
    def admitted(**rule: object) -> bool:
        settings = service_settings(URL, tmp_path, FERN, **rule)
        engine = create_database_engine(URL)
        store = SqlEditionStore(engine, "prn_synthetic0001")
        return _provider(settings, store, engine, "prn_synthetic0001").admitted

    assert not admitted()
    assert admitted(notebook_editions_upload_rule="never_replace_report_duplicates")
    for other in ("never_replace", "true", "never_replace_report_duplicates "):
        with pytest.raises(ValidationError):
            admitted(notebook_editions_upload_rule=other)


def test_t01_the_notebooks_have_a_folder_of_their_own(tmp_path: Path) -> None:
    older = Settings(database_url=URL).meeting_notebooks_remote_folder
    daily = {"report_notebooks_remote_folder": "/Synthetic/Daily"}
    for folder in (older, "/Synthetic/Daily"):
        with pytest.raises(ValidationError, match="folder of its own"):
            service_settings(URL, tmp_path, FERN, notebook_editions_folder=folder, **daily)


def test_t01_the_worker_asks_for_these_steps_once_and_runs_with_that_switch_alone() -> None:
    tree = ast.parse((Path(__file__).parents[2] / "apps" / "worker.py").read_text())
    (cycles,) = (
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_cycles"
    )
    calls = [
        node.func.id
        for node in ast.walk(cycles)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert calls.count("prep_notebook_steps") == 1
    asked = {node.attr for node in ast.walk(cycles.body[2]) if isinstance(node, ast.Attribute)}
    assert "prep_dispatch_enabled" in asked


@pytest.mark.parametrize("enrolled", [frozenset({"series-a"}), frozenset(), None])
def test_t09_a_meeting_that_is_not_enrolled_is_counted_and_nothing_else(
    enrolled: frozenset[str] | None,
) -> None:
    world = World()
    world.rules = EligibilityRules(
        excluded_series_titles=RULES.excluded_series_titles,
        excluded_titles=RULES.excluded_titles,
        enrolled_series_ids=enrolled,
    )
    world.restart()
    world.source.put(
        meeting(1, meeting_series_id="series-a"),
        meeting(2, meeting_series_id="series-b"),
        meeting(3),
    )
    report = world.at(FRIDAY_NOON)
    count = 3 if enrolled is None else len(enrolled)
    wanted = {Disposition.ELIGIBLE: count, Disposition.NOT_ENROLLED: 3 - count}
    assert report.dispositions == {name: n for name, n in wanted.items() if n}
    assert len({job.meeting_id for job in world.ledger.jobs.values()}) == count


def test_the_watchdog_listens_for_the_exchange_when_it_is_on(tmp_path: Path) -> None:
    for on in (False, True):
        given = service_settings(
            URL, tmp_path, FERN, **(EXCHANGE | {"research_exchange_enabled": on})
        )
        assert ("research_exchange" in _parts(given, worker=True)) is on
        assert "research_exchange" not in _parts(given, worker=False)
