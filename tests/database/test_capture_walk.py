"""`capture.list` page by page over a partition larger than any page, on PostgreSQL.

170 captures and 11 more versions of them, several created at the very same moment; the
walk reads each root once, whatever is written while it runs. All text is synthetic.
"""

from __future__ import annotations

import base64
import json
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import text

from my_pa.application.capture_walk import encode_cursor
from my_pa.application.commands import (
    ArchiveCapture,
    CreateCapture,
    ListCaptures,
    ReadCapture,
    ReviseCapture,
)
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.capture.lifecycle import CaptureLifecycleSelector as Which
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.source.registry import issue_identifier
from tests.database.test_record_events_cursor_visibility import listing
from tests.database.test_task_record_events import Runtime

pytestmark = pytest.mark.database

ROOTS, REVISED, ARCHIVED, PAGE = 170, 11, 15, 50
SAME: Final = datetime(2026, 11, 1, 12, tzinfo=UTC)


@pytest.fixture
def runtime(disposable_database: str) -> Iterator[Runtime]:
    composed = Runtime(disposable_database)
    try:
        yield composed
    finally:
        composed.close()


@pytest.fixture
def owner() -> str:
    return issue_identifier(IdKind.PRINCIPAL)


def _create(runtime: Runtime, owner: str, key: str) -> str:
    command = CreateCapture(text=f"Synthetic note {key}", idempotency_key=key)
    return str(runtime.ok(command, principal_id=owner)["capture_id"])


def _revise(runtime: Runtime, owner: str, capture_id: str, key: str) -> None:
    command = ReviseCapture(capture_id, f"Synthetic revision {key}", key)
    runtime.ok(command, principal_id=owner)


def _archive(runtime: Runtime, owner: str, capture_id: str) -> None:
    command = ArchiveCapture(capture_id, 0, f"archive-{capture_id}", "Synthetic reason")
    runtime.ok(command, principal_id=owner)


def _page(
    runtime: Runtime, owner: str, which: Which, cursor: str | None = None
) -> tuple[list[dict[str, Any]], str | None, bool]:
    command = ListCaptures(page_size=PAGE, lifecycle=which, cursor=cursor)
    answer = runtime.invoke(command, principal_id=owner)
    assert answer.error is None, answer.error
    assert answer.result is not None
    assert set(answer.result) == {"captures"}  # the payload is what it always was
    cut = answer.disclosure.truncation
    return answer.result["captures"], cut.next_cursor, cut.is_truncated


def _walk(runtime: Runtime, owner: str, which: Which = Which.ALL) -> list[dict[str, Any]]:
    found, cursor, more = _page(runtime, owner, which)
    while more:
        rows, cursor, more = _page(runtime, owner, which, cursor)
        found += rows
    assert cursor is None
    return found


def _same_moment(runtime: Runtime) -> None:
    """Sixty roots share one creation time, so a page ends inside the tie."""
    with runtime.work_engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(
            text(
                "UPDATE knowledge.captures SET created_at = :at WHERE capture_id IN "
                "(SELECT capture_id FROM knowledge.captures ORDER BY capture_id LIMIT 60)"
            ),
            {"at": SAME},
        )


def test_every_root_once_and_every_change_once(runtime: Runtime, owner: str) -> None:
    roots = [_create(runtime, owner, f"root-{n:04}") for n in range(ROOTS)]
    for n in range(REVISED):
        _revise(runtime, owner, roots[n], f"revise-{n:04}")
    for n in range(ARCHIVED):
        _archive(runtime, owner, roots[-1 - n])
    foreign = _create(runtime, issue_identifier(IdKind.PRINCIPAL), "foreign")
    _same_moment(runtime)

    whole = _walk(runtime, owner)
    assert Counter(one["capture_id"] for one in whole) == Counter(roots)
    assert sum(one["version_count"] for one in whole) == ROOTS + REVISED == 181
    assert foreign not in {one["capture_id"] for one in whole}
    active, archived = (_walk(runtime, owner, one) for one in (Which.ACTIVE, Which.ARCHIVED))
    assert (len(active), len(archived)) == (ROOTS - ARCHIVED, ARCHIVED)

    # A walk under change: a new root, a new version and an archive after its first page.
    mark = listing(
        runtime.work_engine, owner, capability_grants=None, page_size=2
    ).high_watermark_cursor
    rows, cursor, _ = _page(runtime, owner, Which.ALL)
    added = _create(runtime, owner, "during")
    _revise(runtime, owner, roots[0], "during-revise")
    _archive(runtime, owner, roots[20])
    again, _, _ = _page(runtime, owner, Which.ALL, cursor)
    assert _page(runtime, owner, Which.ALL, cursor)[0] == again  # a retry reads the same page
    seen = list(rows)
    while cursor is not None:
        page, cursor, _ = _page(runtime, owner, Which.ALL, cursor)
        seen += page
    assert Counter(one["capture_id"] for one in seen) == Counter(roots)
    # And the three changes come once each from the changed-since feed.
    changed: list[tuple[str, str]] = []
    at: str | None = mark
    while at is not None:
        feed = listing(
            runtime.work_engine,
            owner,
            capability_grants=None,
            record_families=None,
            page_size=2,
            cursor=at,
        )
        changed += [
            (one.record_id, one.event_kind.value)
            for one in feed.events
            if one.record_family.value == "capture"
        ]
        at = feed.next_cursor
    assert sorted(changed) == sorted(
        [(added, "created"), (roots[0], "updated"), (roots[20], "state_changed")]
    )


def test_a_cursor_is_only_a_place_and_only_its_owners(runtime: Runtime, owner: str) -> None:
    roots = [_create(runtime, owner, f"own-{n}") for n in range(3)]
    other = issue_identifier(IdKind.PRINCIPAL)
    theirs = _create(runtime, other, "other")
    cursor = encode_cursor(
        datetime.now(UTC) + timedelta(days=1), roots[0], principal_id=owner, lifecycle=Which.ALL
    )
    assert len(_page(runtime, owner, Which.ALL, cursor)[0]) == 3
    # A changed one, at the edge of the calendar.
    place = json.loads(base64.urlsafe_b64decode(cursor))
    place[1] = "0001-01-01T00:00:00+14:00"
    edge = base64.urlsafe_b64encode(json.dumps(place).encode()).decode()
    for principal, which, token in (
        (other, Which.ALL, cursor),
        (owner, Which.ACTIVE, cursor),
        (owner, Which.ALL, cursor[:-8]),
        (owner, Which.ALL, "not a cursor"),
        (owner, Which.ALL, edge),
    ):
        refused = runtime.invoke(
            ListCaptures(page_size=PAGE, lifecycle=which, cursor=token), principal_id=principal
        )
        assert refused.error is not None
        assert refused.error.code is ErrorCode.INVALID_REQUEST
    denied = runtime.invoke(ReadCapture(capture_id=theirs), principal_id=owner)
    assert denied.error is not None  # another partition's note is refused, and is no empty note
    assert denied.error.code is ErrorCode.NOT_FOUND
    empty = runtime.invoke(
        ListCaptures(page_size=PAGE), principal_id=issue_identifier(IdKind.PRINCIPAL)
    )
    assert empty.error is None
    assert empty.result == {"captures": []}
    # The envelope says this plane is not an enrolled source: that is no claim of emptiness.
    assert empty.disclosure.coverage.state.value == "not_enrolled"
