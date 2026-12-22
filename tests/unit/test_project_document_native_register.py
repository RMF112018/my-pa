"""WP-NIX-2..4, the pure halves: register methods and cursors, quiet windows,
the root priority of extraction scheduling, and the worker's quiet guard.

FAST tier: no database, no file, no model. Every value is SYNTHETIC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from apps.worker import PDI_QUIET_STEPS, quiet_pdi_steps

from my_pa.domain.project_documents.extraction import Candidate, JobStatus, schedule
from my_pa.domain.project_documents.quiet_windows import (
    DEFAULT_QUIET_WINDOWS,
    QuietWindows,
)
from my_pa.domain.project_documents.register import (
    CONTENT_METHODS,
    EnrichmentMethod,
    RegisterCursor,
    counts_payload,
    decode_cursor,
    encode_cursor,
    method_of,
)
from my_pa.infrastructure.jobs.cycle_scheduler import IntervalStep

# --- the enrichment method --------------------------------------------------------------


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        (("unsupported", None, None, None, None), EnrichmentMethod.UNSUPPORTED),
        (("seen", None, None, None, None), EnrichmentMethod.PENDING),
        (("unstable", None, None, None, None), EnrichmentMethod.PENDING),
        (("hashed", None, None, None, None), EnrichmentMethod.PENDING),
        (("hashed", "eligible", None, None, None), EnrichmentMethod.PENDING),
        (("hashed", "deferred", None, None, None), EnrichmentMethod.PENDING),
        (("hashed", "unsupported", None, None, None), EnrichmentMethod.UNSUPPORTED),
        (("hashed", "failed", None, None, None), EnrichmentMethod.FAILED),
        (("hashed", "staged", None, None, None), EnrichmentMethod.PENDING),
        (("hashed", "staged", "eligible", None, None), EnrichmentMethod.PENDING),
        (("hashed", "staged", "failed", None, None), EnrichmentMethod.FAILED),
        (
            ("hashed", "staged", "classified", "content_classified", "not_requested"),
            EnrichmentMethod.CONTENT_RULES,
        ),
        (
            ("hashed", "staged", "classified", "content_classified", "pending"),
            EnrichmentMethod.CONTENT_RULES,
        ),
        (
            ("hashed", "partial", "classified", "content_classified", "done"),
            EnrichmentMethod.CONTENT_MODEL,
        ),
        (
            ("hashed", "staged", "classified", "unresolved", "done"),
            EnrichmentMethod.CONTENT_UNRESOLVED,
        ),
        (
            ("hashed", "deferred", "classified", "path_fallback", "not_applicable"),
            EnrichmentMethod.PATH_ONLY,
        ),
        (
            ("hashed", "unsupported", "classified", "unsupported", "not_applicable"),
            EnrichmentMethod.UNSUPPORTED,
        ),
    ],
)
def test_every_row_has_exactly_one_closed_method(
    inputs: tuple[str, str | None, str | None, str | None, str | None],
    expected: EnrichmentMethod,
) -> None:
    state, extraction, cstate, cstatus, model = inputs
    assert (
        method_of(
            observation_state=state,
            extraction_status=extraction,
            classification_state=cstate,
            classification_status=cstatus,
            model_state=model,
        )
        is expected
    )


def test_only_content_evidenced_methods_count_as_content() -> None:
    assert {EnrichmentMethod.CONTENT_MODEL, EnrichmentMethod.CONTENT_RULES} == CONTENT_METHODS


def test_counts_name_every_method_with_totals() -> None:
    counts = counts_payload(
        {("d1", "content_rules"): 2, ("d1", "pending"): 3, ("d2", "path_only"): 1}
    )
    assert counts["d1"]["content_rules"] == 2 and counts["d1"]["content_model"] == 0
    assert counts["d1"]["content_covered"] == 2 and counts["d1"]["total"] == 5
    assert counts["d2"]["total"] == 1 and counts["d2"]["content_covered"] == 0
    assert set(counts["d1"]) == {m.value for m in EnrichmentMethod} | {"content_covered", "total"}


def test_a_cursor_round_trips_and_garbage_is_not_one() -> None:
    cursor = RegisterCursor(digest="abc", drive_id="nas_" + "0" * 32, path="A/b c.pdf")
    assert decode_cursor(encode_cursor(cursor)) == cursor
    for junk in ("not-a-cursor", "!!!", "e30", "W10", "WyJhIiwxLCJiIl0"):
        assert decode_cursor(junk) is None, junk


# --- quiet windows -------------------------------------------------------------------------


def _at(hour: int, minute: int, *, month: int = 12) -> datetime:
    # 2026-12: America/New_York is UTC-5; 2026-07: UTC-4.
    offset = 5 if month == 12 else 4
    return datetime(
        2026, month, 22 if month == 12 else 15, (hour + offset) % 24, minute, tzinfo=UTC
    )


def test_the_default_windows_cover_each_library_sync_in_new_york_time() -> None:
    quiet = QuietWindows.parse(DEFAULT_QUIET_WINDOWS)
    for hour in (8, 12, 15, 23):
        assert quiet.active(_at(hour, 0)), hour
        assert quiet.active(_at(hour, 0, month=7)), hour
        assert quiet.active(_at(hour - 1, 55)), hour
        assert not quiet.active(_at(hour, 45)), hour
    assert not quiet.active(_at(3, 0)) and not quiet.active(_at(10, 0))


def test_a_window_may_wrap_midnight_and_an_empty_spec_is_never_quiet() -> None:
    quiet = QuietWindows.parse("23:30-00:30")
    assert quiet.active(_at(23, 45)) and quiet.active(_at(0, 15))
    assert not quiet.active(_at(0, 30)) and not quiet.active(_at(23, 29))
    assert not QuietWindows.parse("").active(_at(8, 0))


@pytest.mark.parametrize("spec", ["8:00-9:00", "08:00-08:00", "24:00-01:00", "08:00", "x"])
def test_a_malformed_window_is_refused(spec: str) -> None:
    with pytest.raises(ValueError, match="quiet window"):
        QuietWindows.parse(spec)


def test_an_unknown_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        QuietWindows.parse("08:00-09:00", "Mars/Olympus")


# --- the worker's quiet guard ---------------------------------------------------------------


def _step(name: str, calls: list[str]) -> IntervalStep:
    def run_once() -> bool:
        calls.append(name)
        return True

    return IntervalStep(name=name, event=name, lock_key=1, interval_seconds=60, run_once=run_once)


def test_only_pdi_steps_are_skipped_inside_a_window(capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[str] = []
    steps: list[Any] = [_step("pdi_mirror", calls), _step("comms_poll", calls)]
    quiet = QuietWindows.parse(DEFAULT_QUIET_WINDOWS)
    inside = quiet_pdi_steps(steps, quiet, clock=lambda: _at(8, 5))
    assert all(step.run_once() for step in inside)
    assert calls == ["comms_poll"]
    assert '"quiet_window": 1' in capsys.readouterr().out
    outside = quiet_pdi_steps(steps, quiet, clock=lambda: _at(10, 0))
    for step in outside:
        step.run_once()
    assert calls == ["comms_poll", "pdi_mirror", "comms_poll"]
    assert quiet_pdi_steps(steps, QuietWindows.parse("")) is steps
    assert {"pdi_mirror", "pdi_extraction", "pdi_classification"} <= PDI_QUIET_STEPS


# --- root priority ------------------------------------------------------------------------------


def _candidate(drive: str, path: str, *, fresh: bool = False) -> Candidate:
    return Candidate(
        project_id="prj_x",
        sha256=f"{drive}-{path}",
        extractor_id="text",
        extractor_version="1",
        size=1,
        status=JobStatus.ELIGIBLE,
        reason=None,
        drive_id=drive,
        path=path,
        version="v",
        workspace_id="mcp",
        verified=False,
        fresh=fresh,
        seen_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_the_named_roots_backlog_is_drained_in_order_and_fresh_files_still_lead() -> None:
    found = [
        _candidate("golf", "g1"),
        _candidate("golf", "g2"),
        _candidate("attach", "a1"),
        _candidate("tbrr", "t1"),
        _candidate("tbrr", "t2"),
        _candidate("other", "o1"),
        _candidate("other2", "p1"),
        _candidate("attach", "new", fresh=True),
    ]
    order = [(c.drive_id, c.path) for c in schedule(found, ("tbrr", "golf", "attach"))]
    assert order == [
        ("attach", "new"),
        ("tbrr", "t1"),
        ("tbrr", "t2"),
        ("golf", "g1"),
        ("golf", "g2"),
        ("attach", "a1"),
        ("other", "o1"),
        ("other2", "p1"),
    ]
    # No priority: round-robin across libraries, as before.
    assert [c.path for c in schedule(found)][:4] == ["new", "a1", "g1", "o1"]
