"""BWFP WP7: the observer assignments as the operator writes them."""

from __future__ import annotations

import pytest

from my_pa.bootstrap.settings import SettingsError, load_settings
from my_pa.domain.files.publication_observers import ObserverAssignment, parse_observers
from my_pa.domain.files.workspaces import WorkspaceConfigError

DATABASE = "postgresql+psycopg://synthetic@127.0.0.1:5432/synthetic"
OPEN = "mcp=/srv/synthetic/mcp;clients=one|two|three"


def test_one_row_for_each_observer() -> None:
    assert parse_observers("") == parse_observers(" , ") == ()
    text = "mcp=A folder/b ;creator=one;observers=two|three, work=;observers=one;creator=two"
    assert parse_observers(text) == (
        ObserverAssignment("mcp", "A folder/b", "one", "two"),
        ObserverAssignment("mcp", "A folder/b", "one", "three"),
        ObserverAssignment("work", "", "two", "one"),
    )


@pytest.mark.parametrize(
    "text",
    [
        "mcp",
        "=a;creator=one;observers=two",
        "mcp;creator=one;observers=two",
        "mcp=a;creator=one",
        "mcp=a;observers=two",
        "mcp=a;creator=;observers=two",
        "mcp=a;creator=one;observers=",
        "mcp=a;creator=one;observers=two|",
        "mcp=a;creator=one;observers=two three",
        "mcp=a;creator=one;creator=one;observers=two",
        "mcp=a;creator=one;observers=two;mode=write",
        "mcp=../a;creator=one;observers=two",
        "mcp=/a;creator=one;observers=two",
        "mcp=a;creator=one;observers=one",
        "mcp=a;creator=one;observers=two|two",
        ",".join(f"mcp=f{number};creator=one;observers=two" for number in range(65)),
    ],
)
def test_anything_else_is_refused_without_naming_a_value(text: str) -> None:
    with pytest.raises(WorkspaceConfigError) as refused:
        parse_observers(text)
    assert "one" not in str(refused.value).split() and "two" not in str(refused.value).split()


@pytest.mark.parametrize(
    ("workspaces", "observers", "fits"),
    [
        (OPEN, "mcp=a;creator=one;observers=two", True),
        ("mcp=/srv/synthetic/mcp", "mcp=a;creator=one;observers=anyone", True),
        (OPEN, "mcp=a;creator=one;observers=four", False),
        (OPEN, "mcp=a;creator=four;observers=one", False),
        (OPEN, "work=a;creator=one;observers=two", False),
        (OPEN, "mcp=a;creator=one", False),
    ],
)
def test_a_process_does_not_start_with_an_assignment_that_cannot_work(
    monkeypatch: pytest.MonkeyPatch, workspaces: str, observers: str, fits: bool
) -> None:
    monkeypatch.setenv("MY_PA_DATABASE_URL", DATABASE)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", workspaces)
    monkeypatch.setenv("MY_PA_FILES_PUBLICATION_ENABLED", "true")
    monkeypatch.setenv("MY_PA_FILES_PUBLICATION_OBSERVERS", observers)
    if fits:
        assert load_settings().files_publication_observer_assignments()
        return
    with pytest.raises(SettingsError, match="MY_PA_FILES_PUBLICATION_OBSERVERS"):
        load_settings()


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"MY_PA_FILES_WORKSPACES": ""}, "requires a files workspace"),
        ({"MY_PA_FILES_PUBLICATION_ENABLED": "false"}, "requires MY_PA_FILES_PUBLICATION_ENABLED"),
    ],
)
def test_the_switches_need_what_they_stand_on(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, str], said: str
) -> None:
    """BWFP WP6."""
    settings = {
        "MY_PA_DATABASE_URL": DATABASE,
        "MY_PA_FILES_WORKSPACES": OPEN,
        "MY_PA_FILES_PUBLICATION_ENABLED": "true",
        "MY_PA_FILES_PUBLICATION_ADMITTING": "true",
    }
    for name, value in {**settings, **changes}.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SettingsError, match=said):
        load_settings()
