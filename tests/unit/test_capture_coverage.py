"""Each plane of captures and knowledge answers for itself; every id is synthetic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.domain.capture.coverage import CaptureRoot, Plane, captures_read, corpus, graph
from my_pa.domain.common.coverage import CoverageState

#: 170 roots, 11 of them with a second version.
ROOTS: Final = [CaptureRoot(f"cap_{n:04}", 2 if n < 11 else 1) for n in range(170)]
ALL: Final = {(one.capture_id, n) for one in ROOTS for n in range(1, one.versions + 1)}


def test_the_whole_walk_read_to_the_end_is_complete() -> None:
    found = captures_read([*ROOTS, *ROOTS[:50]], ALL, walk_finished=True)  # a page twice
    assert (found.state, found.roots, found.versions, found.read) == (
        Plane.COMPLETE,
        170,
        181,
        181,
    )


def test_what_is_not_read_is_named() -> None:
    ten = {(f"cap_{n:04}", 1) for n in range(10)}
    found = captures_read(ROOTS, ALL - ten, walk_finished=True)
    assert (found.state, found.read, set(found.unread)) == (Plane.PARTIAL, 171, ten)
    cut = captures_read(ROOTS, ALL, walk_finished=True, cut={("cap_0100", 1)})
    assert (cut.state, cut.unread) == (Plane.PARTIAL, (("cap_0100", 1),))
    denied = captures_read(ROOTS, ALL, walk_finished=True, denied={("cap_0100", 1)})
    assert (denied.state, denied.unread, denied.read) == (Plane.PARTIAL, (), 180)
    # The first page alone, all of it read, is no catalog.
    page = ROOTS[:100]
    read = {one for one in ALL if one[0] in {root.capture_id for root in page}}
    assert captures_read(page, read, walk_finished=False).state is Plane.PARTIAL
    with pytest.raises(ValueError, match="1 versions"):
        captures_read(ROOTS, {("cap_9999", 1)}, walk_finished=True)
    assert captures_read([], (), walk_finished=True).state is Plane.EMPTY
    assert captures_read([], (), walk_finished=False).state is Plane.PARTIAL


def test_a_corpus_that_is_not_enrolled_is_not_an_empty_one() -> None:
    assert corpus(CoverageState.NOT_ENROLLED, 0) is Plane.NOT_ENROLLED
    assert corpus(CoverageState.PROCESSED, 0) is Plane.EMPTY
    assert corpus(CoverageState.UNAVAILABLE, 0) is Plane.UNKNOWN
    assert corpus(CoverageState.STALE, 0) is Plane.STALE


def test_an_old_graph_is_stale() -> None:
    now = datetime(2026, 12, 29, tzinfo=UTC)
    assert graph(now - timedelta(days=64), now) is Plane.STALE
    assert graph(now, now) is Plane.COMPLETE
    assert graph(None, now) is Plane.UNKNOWN  # nor does an unbound notebook say "no notes"
