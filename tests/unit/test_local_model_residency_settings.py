"""Owner 2026-12-21: sweep models unload soon after a pass and wait for Mac capacity.

The settings validate the residency and capacity endpoint, and the factory hands
both to sweep models only: an interactive query keeps the runtime default
residency and is never refused for the Mac being busy.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from my_pa.bootstrap.local_model import local_model
from my_pa.bootstrap.settings import Settings, SettingsError

_DB = "postgresql+psycopg://x@localhost/x"
_CAPACITY = "http://100.64.0.9:11435/capacity"


def _settings(**values: object) -> Settings:
    return Settings(
        database_url=_DB,
        local_model_enabled=True,
        local_model_url="http://100.64.0.9:11434",
        **values,  # type: ignore[arg-type]
    )


def test_the_defaults_are_a_short_residency_and_no_capacity_gate() -> None:
    settings = _settings()
    assert settings.local_model_keep_alive_seconds == 60
    assert settings.local_model_capacity_url == ""
    model = local_model(settings)
    assert (model._keep_alive_s, model._capacity_url) == (60, None)


def test_sweeps_get_both_and_queries_get_neither() -> None:
    settings = _settings(local_model_keep_alive_seconds=90, local_model_capacity_url=_CAPACITY)
    sweep = local_model(settings)
    assert (sweep._keep_alive_s, sweep._capacity_url) == (90, _CAPACITY)
    query = local_model(settings, for_queries=True)
    assert (query._keep_alive_s, query._capacity_url) == (None, None)


def test_zero_keep_alive_sends_none() -> None:
    assert local_model(_settings(local_model_keep_alive_seconds=0))._keep_alive_s is None


@pytest.mark.parametrize("seconds", [-1, 3601])
def test_keep_alive_is_bounded(seconds: int) -> None:
    with pytest.raises(ValidationError):
        _settings(local_model_keep_alive_seconds=seconds)


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "http://user:pw@host:11435/capacity", "http://host/capacity?x=1", "x"],
)
def test_a_bad_capacity_url_is_refused(url: str) -> None:
    with pytest.raises((ValidationError, SettingsError)):
        _settings(local_model_capacity_url=url)


def test_the_capacity_url_is_hidden_from_repr() -> None:
    assert Settings.model_fields["local_model_capacity_url"].repr is False
