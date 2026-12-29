"""What was readable before a cutoff, and the ledger of the store with the original exports.

The scale is a real day's: 478 candidate threads, 41 late messages in 31 conversations, 138
omitted and 16 cut bodies. Every value is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.application.communications_search import MAX_COVERAGE_ITEMS, _Cutoff
from my_pa.domain.communications.availability import (
    Eligibility,
    SnapshotClocks,
    complete_through,
    eligibility,
    stages,
)
from my_pa.domain.communications.corpus import Interval
from my_pa.domain.communications.export_ledger import Copy, MessageState, reconcile_exports
from my_pa.domain.communications.model import CanonicalKey, IdentityState

CUTOFF: Final = datetime(2026, 11, 20, 8, tzinfo=UTC)
TICK: Final = timedelta(microseconds=1)
HOUR: Final = timedelta(hours=1)


def _clocks(recorded: datetime | None, proven: datetime | None) -> SnapshotClocks:
    return SnapshotClocks("isnp_a", recorded or CUTOFF - HOUR, recorded, proven)


@pytest.mark.parametrize(
    ("recorded", "proven", "expected"),
    [
        (CUTOFF - HOUR, CUTOFF - TICK, Eligibility.BEFORE),
        (CUTOFF - HOUR, CUTOFF, Eligibility.UNPROVEN),  # exactly at the cutoff is not before
        (CUTOFF - TICK, CUTOFF + TICK, Eligibility.UNPROVEN),  # it spans the cutoff
        (CUTOFF, CUTOFF + TICK, Eligibility.AFTER),
        (CUTOFF - HOUR, None, Eligibility.UNPROVEN),  # its run never finished
        (None, None, Eligibility.UNPROVEN),
    ],
)
def test_the_cutoff_is_strict_to_the_microsecond(
    recorded: datetime | None, proven: datetime | None, expected: Eligibility
) -> None:
    assert eligibility(_clocks(recorded, proven), CUTOFF) is expected


def test_a_batch_nobody_knows_is_unproven() -> None:
    assert eligibility(None, CUTOFF) is Eligibility.UNPROVEN


def test_each_stage_is_measured_or_unknown() -> None:
    clocks = SnapshotClocks(
        "isnp_a",
        first_seen_at=CUTOFF - 3 * HOUR,
        recorded_at=CUTOFF - 2 * HOUR,
        proven_at=None,
        window_end=CUTOFF - 5 * HOUR,
    )
    measured = stages(clocks)
    assert (measured.window_end_to_seen, measured.seen_to_recorded) == (7200, 3600)
    assert measured.recorded_to_proven is None
    assert (measured.export_finalized, measured.export_durable) == (None, None)
    assert stages(replace(clocks, window_end=None)).window_end_to_seen is None


def test_the_watermark_never_passes_a_hole() -> None:
    day = timedelta(days=1)
    start = CUTOFF - 5 * day
    second = timedelta(seconds=1)
    first = Interval(start, start + day - second)
    after_the_hole = Interval(start + 2 * day, start + 4 * day)
    assert complete_through([first, after_the_hole], start) == first.end
    assert complete_through([after_the_hole], start) is None
    assert complete_through([], start) is None


# --- the ledger ------------------------------------------------------------------------------


def _copy(n: int, *, thread: int | None = None, **more: object) -> Copy:
    base = Copy(
        key=CanonicalKey("mbx", IdentityState.PROVIDER_RETURNED, f"<{n:04}@example.invalid>"),
        conversation_id=f"thread-{n if thread is None else thread:04}",
        sender="alpha@example.invalid",
        body_sha256=f"{n:064x}",
        whole_body=True,
        file_sha256="e" * 64,
        ordinal=n,
        readable_by=CUTOFF - HOUR,
    )
    return replace(base, **more)  # type: ignore[arg-type]


def _corpus() -> list[Copy]:
    """478 threads in the store, and 41 more messages in 31 of them that came late."""
    native = [_copy(n, native=True, file_sha256="") for n in range(478)]
    late = [
        _copy(
            1000 + n,
            thread=n % 31,
            native=True,
            file_sha256="",
            readable_by=CUTOFF + HOUR,
            not_before=CUTOFF + HOUR - TICK,
        )
        for n in range(41)
    ]
    return native + late


def test_a_whole_corpus_is_complete_and_late_messages_are_not_in_it() -> None:
    ledger = reconcile_exports(_corpus(), cutoff=CUTOFF, range_covered=True)
    assert ledger.messages == {"after_cutoff": 41, "native": 478}
    assert ledger.conversations == 478
    assert ledger.complete
    assert not reconcile_exports(_corpus(), cutoff=CUTOFF, range_covered=False).complete


def test_an_export_readable_in_time_recovers_what_reached_the_store_late() -> None:
    exports = [_copy(1000 + n, thread=n % 31, file_sha256="f" * 64) for n in range(41)]
    overlap = [_copy(n, file_sha256="f" * 64) for n in range(57)]  # already in the store
    ledger = reconcile_exports(
        [*_corpus(), *exports, *overlap, *exports], cutoff=CUTOFF, range_covered=True
    )
    assert ledger.messages == {"from_export": 41, "native": 478}  # no message twice
    recovered = next(line for line in ledger.lines if line.state is MessageState.FROM_EXPORT)
    assert recovered.rests_on is not None
    assert (recovered.rests_on.file_sha256, recovered.rests_on.ordinal) == ("f" * 64, 1000)
    assert ledger.conversations == 478


def test_an_export_without_a_proven_moment_recovers_nothing() -> None:
    unproven = [_copy(1000, thread=0, file_sha256="f" * 64, readable_by=None)]
    ledger = reconcile_exports([*_corpus(), *unproven], cutoff=CUTOFF, range_covered=True)
    assert ledger.messages == {"after_cutoff": 40, "native": 478, "unproven": 1}
    assert not ledger.complete


def test_cut_bodies_conflicts_and_lost_identities_are_held_by_name() -> None:
    corpus = _corpus()
    for n in range(138 + 16):
        corpus[n] = replace(corpus[n], whole_body=False)
    corpus.append(_copy(200, file_sha256="f" * 64, body_sha256="d" * 64))
    corpus.append(_copy(201, file_sha256="f" * 64, sender="bravo@example.invalid"))
    # The whole body of a cut one, whose digest is of the part.
    corpus[0] = replace(corpus[0], cut=True)
    corpus.append(_copy(0, file_sha256="f" * 64, body_sha256="c" * 64))
    # Two that are cut at different places: neither says the other is wrong.
    corpus[1] = replace(corpus[1], cut=True)
    corpus.append(_copy(1, file_sha256="f" * 64, body_sha256="c" * 64, cut=True, whole_body=False))
    ledger = reconcile_exports(
        corpus, cutoff=CUTOFF, range_covered=True, unusable=[("f" * 64, 9), ("f" * 64, 9)]
    )
    assert ledger.messages == {
        "after_cutoff": 41,
        "body_partial": 153,
        "conflict": 2,
        "from_export": 1,
        "native": 322,
    }
    assert sum(ledger.messages.values()) == 478 + 41
    assert ledger.unusable == (("f" * 64, 9),)
    assert not ledger.complete


def test_a_correction_after_the_cutoff_is_no_conflict_before_it() -> None:
    later = _copy(3, file_sha256="f" * 64, body_sha256="d" * 64, readable_by=CUTOFF)
    ledger = reconcile_exports([*_corpus(), later], cutoff=CUTOFF, range_covered=True)
    assert ledger.messages["native"] == 478
    assert "conflict" not in ledger.messages


def test_messages_that_name_no_conversation_are_each_their_own() -> None:
    corpus = [_copy(n, native=True, conversation_id=None) for n in range(3)]
    ledger = reconcile_exports([*corpus, _copy(9)], cutoff=CUTOFF, range_covered=True)
    assert ledger.conversations == 4


def test_the_newest_unproven_batches_are_named_and_the_rest_counted() -> None:
    first = datetime(2027, 2, 1, tzinfo=UTC)
    clocks = {
        f"b{n:02}": SnapshotClocks(f"b{n:02}", first + timedelta(hours=60 - n), None, None)
        for n in range(60)
    }
    known = _Cutoff(first + timedelta(days=30), clocks).as_known()
    assert known.batches == {"unproven": 60}
    # Seen last, named last: b19 down to b00.
    assert known.unproven == tuple(f"b{n:02}" for n in range(MAX_COVERAGE_ITEMS - 1, -1, -1))
