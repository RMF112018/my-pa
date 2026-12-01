"""The Meeting history rules, pure (WP-SERIESCTX, `meeting_history_v1`).

The title normalization (whitespace, the leading markers, case folding), the
window (180 days before the start, and begun before the read instant), and
`select_history`: the series and title-and-attendee bases, their union and
deduplication, the strongest basis, newest first, at most 3 with the total.
Every title, address and id is synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.domain.meeting.context import (
    HISTORY_EXCLUDED_STATUSES,
    HISTORY_LOOKBACK_DAYS,
    HISTORY_RULE,
    HISTORY_TITLE_PREFIXES,
    MAX_HISTORY_OCCURRENCES,
    HistoryBasis,
    HistoryTarget,
    PastOccurrence,
    history_window,
    normalized_meeting_title,
    select_history,
)
from my_pa.domain.meeting.model import MeetingStatus

START: Final = datetime(2026, 11, 20, 15, tzinfo=UTC)
NOW: Final = datetime(2026, 11, 21, 12, tzinfo=UTC)
GUEST: Final = "guest@example.test"


def test_the_rule_and_its_constants() -> None:
    assert HISTORY_RULE == "meeting_history_v1"
    assert HISTORY_LOOKBACK_DAYS == 180
    assert MAX_HISTORY_OCCURRENCES == 3
    assert frozenset({MeetingStatus.CANCELLED}) == HISTORY_EXCLUDED_STATUSES
    assert HISTORY_TITLE_PREFIXES == ("canceled:", "cancelled:", "updated:")


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Weekly OAC", "weekly oac"),
        ("  Weekly \t OAC\n", "weekly oac"),
        ("Canceled: Weekly OAC", "weekly oac"),
        ("CANCELLED:Weekly OAC", "weekly oac"),
        ("Updated:  Weekly OAC", "weekly oac"),
        ("Updated: Canceled: Weekly OAC", "weekly oac"),
        ("Weekly OAC Updated:", "weekly oac updated:"),
        ("Re: Weekly OAC", "re: weekly oac"),
        ("Canceled:", ""),
        ("STRASSE review", "strasse review"),
        ("Straße review", "strasse review"),
        ("Weekly\u00a0OAC", "weekly oac"),
    ],
)
def test_a_title_is_normalized(title: str, expected: str) -> None:
    assert normalized_meeting_title(title) == expected


def test_the_window_is_180_days_before_and_ends_at_the_earlier_of_start_and_now() -> None:
    past = history_window(START, NOW)
    assert past.start == START - timedelta(days=180)
    assert past.until == START
    upcoming = START + timedelta(days=7)
    future = history_window(upcoming, NOW)
    assert (future.start, future.until) == (upcoming - timedelta(days=180), NOW)
    far = NOW + timedelta(days=400)
    beyond = history_window(far, NOW)
    assert beyond.start == beyond.until == NOW


def _target(
    *,
    series: str | None = "mser_a",
    title: str = "Weekly OAC",
    entities: frozenset[str] = frozenset(),
    emails: frozenset[str] = frozenset({GUEST}),
) -> HistoryTarget:
    return HistoryTarget(
        meeting_id="mtg_target",
        meeting_series_id=series,
        title_key=normalized_meeting_title(title),
        window=history_window(START, NOW),
        entity_ids=entities,
        emails=emails,
    )


def _past(
    meeting_id: str,
    days: int,
    *,
    series: str | None = None,
    title: str = "Weekly OAC",
    entities: frozenset[str] = frozenset(),
    emails: frozenset[str] = frozenset({GUEST}),
) -> PastOccurrence:
    return PastOccurrence(
        meeting_id=meeting_id,
        meeting_series_id=series,
        title=title,
        start_at=START - timedelta(days=days),
        entity_ids=entities,
        emails=emails,
    )


def test_the_series_basis() -> None:
    chosen = select_history(
        _target(), [_past("mtg_1", 7, series="mser_a", title="Other", emails=frozenset())]
    )
    assert chosen.basis is HistoryBasis.SERIES
    assert [(o.meeting_id, b) for o, b in chosen.occurrences] == [("mtg_1", HistoryBasis.SERIES)]


def test_the_title_and_attendee_basis_by_email_case_insensitively() -> None:
    chosen = select_history(
        _target(series=None),
        [
            _past(
                "mtg_1", 7, title="Canceled: weekly  oac", emails=frozenset({"GUEST@example.TEST"})
            )
        ],
    )
    assert chosen.basis is HistoryBasis.TITLE_AND_ATTENDEES
    assert chosen.total == 1


def test_the_title_and_attendee_basis_by_entity() -> None:
    entity = "ent_" + "a" * 26
    chosen = select_history(
        _target(series=None, entities=frozenset({entity}), emails=frozenset()),
        [_past("mtg_1", 7, entities=frozenset({entity}), emails=frozenset())],
    )
    assert chosen.basis is HistoryBasis.TITLE_AND_ATTENDEES


def test_no_attendee_overlap_is_no_match() -> None:
    chosen = select_history(
        _target(series=None),
        [_past("mtg_1", 7, emails=frozenset({"other@example.test"}))],
    )
    assert (chosen.basis, chosen.occurrences, chosen.total) == (HistoryBasis.NONE, (), 0)
    assert not chosen.truncated


def test_a_target_without_other_attendees_matches_by_series_only() -> None:
    chosen = select_history(
        _target(emails=frozenset()),
        [_past("mtg_1", 7, emails=frozenset()), _past("mtg_2", 8, series="mser_a")],
    )
    assert [o.meeting_id for o, _ in chosen.occurrences] == ["mtg_2"]


def test_a_different_title_is_no_title_match() -> None:
    chosen = select_history(_target(series=None), [_past("mtg_1", 7, title="Weekly OAC 2")])
    assert chosen.total == 0


def test_an_empty_title_key_matches_nothing_by_title() -> None:
    chosen = select_history(
        _target(series=None, title="Canceled:"), [_past("mtg_1", 7, title="Updated:")]
    )
    assert chosen.total == 0


def test_the_union_is_deduplicated_under_the_strongest_basis() -> None:
    both = _past("mtg_1", 7, series="mser_a")
    chosen = select_history(
        _target(),
        [both, both, _past("mtg_2", 14), _past("mtg_target", 1, series="mser_a")],
    )
    assert [(o.meeting_id, b) for o, b in chosen.occurrences] == [
        ("mtg_1", HistoryBasis.SERIES),
        ("mtg_2", HistoryBasis.TITLE_AND_ATTENDEES),
    ]
    assert (chosen.basis, chosen.total) == (HistoryBasis.SERIES, 2)


def test_the_basis_is_the_strongest_of_every_match_not_only_those_kept() -> None:
    title_only = [_past(f"mtg_{n}", n) for n in range(1, 4)]
    chosen = select_history(_target(), [*title_only, _past("mtg_9", 90, series="mser_a")])
    assert all(b is HistoryBasis.TITLE_AND_ATTENDEES for _, b in chosen.occurrences)
    assert chosen.basis is HistoryBasis.SERIES


def test_newest_first_at_most_three_with_the_total() -> None:
    occurrences = [_past(f"mtg_{n}", n, series="mser_a") for n in (30, 7, 14, 21, 28)]
    occurrences.append(_past("mtg_0b", 7, series="mser_a"))
    chosen = select_history(_target(), occurrences)
    assert [o.meeting_id for o, _ in chosen.occurrences] == ["mtg_0b", "mtg_7", "mtg_14"]
    assert (chosen.total, chosen.truncated) == (6, True)
    exactly = select_history(_target(), occurrences[:3])
    assert (exactly.total, exactly.truncated) == (3, False)
