"""SCI-WP10 slice 1: change events since a watermark (SCI-T050).

Typed events, the fail-closed parser (unknown family, extra or missing keys,
non-int sequence, float values) and the batch window (sorted, replay folded,
conflicting duplicates and out-of-window events refused). Synthetic data only.
"""

from __future__ import annotations

import pytest

from my_pa.domain.sci_incremental.events import (
    ChangeBatch,
    ChangeEvent,
    parse_change_event,
)
from my_pa.domain.sci_incremental.vocabulary import MAX_BATCH_EVENTS
from my_pa.domain.sci_situations.vocabulary import FenceFamily, InvalidSciValueError


def _document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
        "sequence": 7,
        "family": "record_event",
        "native_id": "task_0001",
        "version": 4812,
        "recorded_at": 1_700_000_000_000_000,
    }
    document.update(overrides)
    return document


def test_a_document_parses_into_a_typed_event() -> None:
    event = parse_change_event(_document())
    assert event == ChangeEvent(
        7, FenceFamily.RECORD_EVENT, "task_0001", 4812, 1_700_000_000_000_000
    )
    assert event.input_key == (FenceFamily.RECORD_EVENT, "task_0001")
    opaque = parse_change_event(_document(family="report_derivation", version="prd_aaaa0001"))
    assert opaque.version == "prd_aaaa0001"


@pytest.mark.parametrize(
    "overrides",
    [
        {"family": "record_events"},
        {"family": "RECORD_EVENT"},
        {"family": 3},
        {"sequence": 0},
        {"sequence": True},
        {"sequence": "7"},
        {"version": -1},
        {"version": 1.5},
        {"version": "has space"},
        {"version": ""},
        {"native_id": "task 0001"},
        {"native_id": ""},
        {"recorded_at": -1},
        {"recorded_at": 1.0},
        {"recorded_at": False},
    ],
)
def test_a_malformed_document_fails_closed(overrides: dict[str, object]) -> None:
    with pytest.raises(InvalidSciValueError):
        parse_change_event(_document(**overrides))


def test_extra_or_missing_keys_and_non_mappings_are_refused() -> None:
    with pytest.raises(InvalidSciValueError):
        parse_change_event({**_document(), "principal_id": "p-1"})
    missing = _document()
    del missing["recorded_at"]
    with pytest.raises(InvalidSciValueError):
        parse_change_event(missing)
    with pytest.raises(InvalidSciValueError):
        parse_change_event([("sequence", 7)])


def test_a_raw_string_never_stands_in_for_a_family() -> None:
    with pytest.raises(InvalidSciValueError):
        ChangeEvent(1, "record_event", "task_0001", 1, 0)  # type: ignore[arg-type]


def _event(sequence: int, version: int = 1, key: str = "task_0001") -> ChangeEvent:
    return ChangeEvent(sequence, FenceFamily.RECORD_EVENT, key, version, sequence * 10)


def test_a_batch_sorts_by_sequence_and_folds_an_exact_replay() -> None:
    batch = ChangeBatch.of(10, 20, [_event(15), _event(12), _event(15)])
    assert [event.sequence for event in batch.events] == [12, 15]
    assert batch == ChangeBatch.of(10, 20, [_event(12), _event(15)])


def test_two_different_events_at_one_sequence_are_refused() -> None:
    with pytest.raises(InvalidSciValueError):
        ChangeBatch.of(10, 20, [_event(15, 1), _event(15, 2)])


@pytest.mark.parametrize("sequence", [10, 9, 21])
def test_an_event_outside_the_window_is_refused(sequence: int) -> None:
    with pytest.raises(InvalidSciValueError):
        ChangeBatch.of(10, 20, [_event(sequence)])


def test_the_window_reads_forward_and_is_bounded() -> None:
    with pytest.raises(InvalidSciValueError):
        ChangeBatch.of(10, 9, [])
    with pytest.raises(InvalidSciValueError):
        ChangeBatch.of(-1, 5, [])
    assert ChangeBatch.of(10, 10, []).events == ()
    too_many = [_event(number) for number in range(1, MAX_BATCH_EVENTS + 2)]
    with pytest.raises(InvalidSciValueError):
        ChangeBatch.of(0, MAX_BATCH_EVENTS + 1, too_many)
    with pytest.raises(InvalidSciValueError):
        ChangeBatch.of(0, 5, ["not an event"])  # type: ignore[list-item]
