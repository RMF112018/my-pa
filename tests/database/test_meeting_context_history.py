"""WP-SERIESCTX: a Meeting's earlier occurrences in `meetings.context.read`, against PostgreSQL.

`meeting_history_v1` end to end: the series basis, the title-and-attendee
basis (the normalized title, an attendee other than the owner by Entity or
case-insensitive email), their union deduplicated, cancelled occurrences
skipped, the 180-day window and the read instant, newest first at most 3 with
the total, each occurrence's current prep and note heads as metadata only,
the Principal partition, the server's title prefilter (exact on printable
ASCII, every other title passed to Python), and the statement count (one for
the batch's candidates, one for the heads of the occurrences kept, whatever
the number of Meetings). Every title, address and text is synthetic.

Meetings are not subject to smoke-fixture retirement (its markers name only
`cmsg`, `isrc`, `spub`, `sscn`, `sscv` and `sser` records), so there is no
retired-fixture case here.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Final

import pytest

from my_pa.application.commands import UpdateMeeting
from my_pa.domain.meeting.context import (
    HistoryTarget,
    history_window,
    normalized_meeting_title,
)
from my_pa.domain.meeting.model import MeetingNotesMode, MeetingStatus
from tests.database.communications_search_world import NOW, unit_of_work
from tests.database.test_meeting_context_communications import (
    SELF,
    START,
    A,
    B,
    Scene,
    _statements,
    scene_for,
)

pytestmark = pytest.mark.database

DAY: Final = timedelta(days=1)


@pytest.fixture
def scene(disposable_database: str) -> Iterator[Scene]:
    yield from scene_for(disposable_database, background=0)


def _meeting(scene: Scene, key: str, title: str, days: float, **fields: object) -> str:
    """A Meeting `days` before START (START itself for 0)."""
    return scene.meeting(key, title=title, start_at=START - days * DAY, **fields)


def _series(scene: Scene, meeting_id: str) -> str:
    with scene.engine.connect() as connection:
        from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository

        view = SqlMeetingRepository(connection).read_meeting(scene.principal_id, meeting_id)
    assert view is not None and view.meeting_series_id is not None
    return view.meeting_series_id


def _version(scene: Scene, meeting_id: str) -> int:
    with scene.engine.connect() as connection:
        from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository

        view = SqlMeetingRepository(connection).read_meeting(scene.principal_id, meeting_id)
    assert view is not None
    return view.version


def _update(scene: Scene, meeting_id: str, key: str, **fields: object) -> None:
    scene.ok(
        UpdateMeeting(
            meeting_id=meeting_id,
            expected_version=_version(scene, meeting_id),
            idempotency_key=key,
            **fields,  # type: ignore[arg-type]
        )
    )


def _history(scene: Scene, meeting_id: str) -> dict[str, object]:
    from my_pa.application.meeting_context import context_payload

    payload = context_payload(scene.read([meeting_id]))
    return payload["meetings"][0]["history"]  # type: ignore[index,no-any-return]


def _ids(history: dict[str, object]) -> list[str]:
    return [o["meeting_id"] for o in history["occurrences"]]  # type: ignore[attr-defined,index]


# ---- bases -------------------------------------------------------------------------------------


def test_the_series_basis_with_the_latest_heads_as_metadata(scene: Scene) -> None:
    first = _meeting(
        scene,
        "s1",
        "Weekly OAC",
        14,
        series_title="Synthetic OAC",
        notes_markdown="first notes",
        prep_markdown="first prep",
    )
    series = _series(scene, first)
    # A second note version and a second prep version: the latest are answered.
    _update(
        scene,
        first,
        "s1-notes",
        notes_mode=MeetingNotesMode.REPLACE,
        notes_markdown="SECOND-NOTES-BODY",
    )
    _update(scene, first, "s1-prep", prep_markdown="second prep")
    renamed = _meeting(scene, "s2", "Renamed OAC", 7, meeting_series_id=series)
    target = _meeting(scene, "s3", "Weekly OAC", 0, meeting_series_id=series)
    history = _history(scene, target)
    assert history["basis"] == "series"
    assert _ids(history) == [renamed, first]
    newest, oldest = history["occurrences"]  # type: ignore[misc]
    assert (newest["basis"], newest["notes"], newest["prep"]) == ("series", None, None)
    assert oldest["title"] == "Weekly OAC"
    assert oldest["start_at"] == "2026-11-07T09:00:00.000Z"
    notes = oldest["notes"]
    assert (notes["version_number"], notes["character_count"], notes["is_current"]) == (
        2,
        len("SECOND-NOTES-BODY"),
        True,
    )
    assert notes["note_version_id"] and notes["supersedes_note_version_id"]
    assert set(oldest["prep"]) == {"prep_version_id", "version_number"}
    assert oldest["prep"]["version_number"] == 2
    assert (history["occurrences_total"], history["truncated"]) == (2, False)
    assert "SECOND-NOTES-BODY" not in repr(history)


def test_the_title_and_attendee_basis_with_the_normalization_prefixes(scene: Scene) -> None:
    hits = [
        _meeting(scene, "t1", "Canceled: Weekly OAC", 1, emails=(A.upper(),)),
        _meeting(scene, "t2", "  updated:weekly   oac ", 2, emails=(A,)),
        _meeting(scene, "t3", "CANCELLED: Updated: WEEKLY OAC", 3, emails=(A, B)),
    ]
    _meeting(scene, "miss-title", "Weekly OAC follow-up", 4, emails=(A,))
    _meeting(scene, "miss-prefix", "Re: Weekly OAC", 5, emails=(A,))
    target = _meeting(scene, "t0", "Weekly OAC", 0, emails=(A, SELF))
    history = _history(scene, target)
    assert history["basis"] == "title_and_attendees"
    assert _ids(history) == hits
    assert history["occurrences_total"] == 3


def test_the_title_and_attendee_basis_by_entity(scene: Scene) -> None:
    person = scene.mine.person_ids[0]
    past = _meeting(scene, "e1", "Design sync", 3, attendees=({"entity_id": person},))
    target = _meeting(scene, "e0", "Design sync", 0, attendees=({"entity_id": person},))
    assert _ids(_history(scene, target)) == [past]


def test_no_attendee_overlap_and_the_owner_alone_are_no_match(scene: Scene) -> None:
    _meeting(scene, "n1", "Weekly OAC", 1, emails=(B,))
    _meeting(scene, "n2", "Weekly OAC", 2, emails=(SELF,))
    _meeting(scene, "n3", "Weekly OAC", 3)
    target = _meeting(scene, "n0", "Weekly OAC", 0, emails=(A, SELF))
    history = _history(scene, target)
    assert (history["basis"], history["occurrences"], history["occurrences_total"]) == (
        "none",
        [],
        0,
    )


def test_removed_attendee_is_no_overlap(scene: Scene) -> None:
    """Only active attendees link two Meetings: one removed since does not."""
    past = _meeting(scene, "r1", "Weekly OAC", 1, emails=(A,))
    _update(scene, past, "r1-replace", attendees_replace=({"email": B},))
    target = _meeting(scene, "r0", "Weekly OAC", 0, emails=(A,))
    assert _history(scene, target)["occurrences"] == []


def test_the_union_is_deduplicated_under_the_strongest_basis(scene: Scene) -> None:
    first = _meeting(scene, "u1", "Weekly OAC", 10, series_title="Synthetic union", emails=(A,))
    series = _series(scene, first)
    titled = _meeting(scene, "u2", "Weekly OAC", 5, emails=(A,))
    target = _meeting(scene, "u0", "Weekly OAC", 0, meeting_series_id=series, emails=(A,))
    history = _history(scene, target)
    assert _ids(history) == [titled, first]
    assert [o["basis"] for o in history["occurrences"]] == [  # type: ignore[attr-defined]
        "title_and_attendees",
        "series",
    ]
    assert (history["basis"], history["occurrences_total"]) == ("series", 2)


def test_a_non_ascii_title_is_decided_by_case_folding(scene: Scene) -> None:
    """The server passes every non-printable-ASCII title; Python's `casefold` decides it."""
    sharp = _meeting(scene, "x1", "Straße review", 1, emails=(A,))
    _meeting(scene, "x2", "Straße weekly", 2, emails=(A,))
    target = _meeting(scene, "x0", "STRASSE REVIEW", 0, emails=(A,))
    assert _ids(_history(scene, target)) == [sharp]


# ---- filters -----------------------------------------------------------------------------------


def test_cancelled_occurrences_are_skipped(scene: Scene) -> None:
    kept = _meeting(scene, "c1", "Weekly OAC", 2, emails=(A,))
    cancelled = _meeting(scene, "c2", "Weekly OAC", 1, emails=(A,))
    _update(scene, cancelled, "c2-cancel", status=MeetingStatus.CANCELLED)
    target = _meeting(scene, "c0", "Weekly OAC", 0, emails=(A,))
    assert _ids(_history(scene, target)) == [kept]


def test_the_180_day_window_and_the_read_instant(scene: Scene) -> None:
    edge = _meeting(scene, "w1", "Weekly OAC", 180, emails=(A,))
    _meeting(scene, "w2", "Weekly OAC", 180 + 1 / 86400, emails=(A,))
    # Upcoming: after the read instant, though before the target: not history.
    upcoming_target = scene.meeting("w0", title="Weekly OAC", start_at=NOW + 7 * DAY, emails=(A,))
    _ = scene.meeting("w3", title="Weekly OAC", start_at=NOW + DAY, emails=(A,))
    target = _meeting(scene, "w4", "Weekly OAC", 0, emails=(A,))
    assert _ids(_history(scene, target)) == [edge]
    # The upcoming Meeting's window ends now: the Meeting at START only.
    assert _ids(_history(scene, upcoming_target)) == [target]


def test_newest_first_at_most_three_with_the_total(scene: Scene) -> None:
    made = [_meeting(scene, f"k{n}", "Weekly OAC", n, emails=(A,)) for n in (5, 1, 4, 2, 3)]
    target = _meeting(scene, "k0", "Weekly OAC", 0, emails=(A,))
    history = _history(scene, target)
    by_age = dict(zip((5, 1, 4, 2, 3), made, strict=True))
    assert _ids(history) == [by_age[1], by_age[2], by_age[3]]
    assert (history["occurrences_total"], history["truncated"]) == (5, True)


def test_another_principals_meeting_never_appears(scene: Scene) -> None:
    theirs = scene.theirs.principal.principal_id
    scene.meeting("f1", title="Weekly OAC", start_at=START - DAY, emails=(A,), principal_id=theirs)
    target = _meeting(scene, "f0", "Weekly OAC", 0, emails=(A,))
    assert _history(scene, target)["occurrences"] == []


# ---- the statements ----------------------------------------------------------------------------


def test_the_prefilter_is_exact_on_printable_ascii(scene: Scene) -> None:
    """The candidate statement returns no ASCII title that normalizes differently."""
    same = _meeting(scene, "p1", " CANCELED:  weekly oac", 1)
    _meeting(scene, "p2", "Weekly OAC 2", 2)
    _meeting(scene, "p3", "Weekly  OACs", 3)
    non_ascii = _meeting(scene, "p4", "Wöchentlich", 4)
    target = HistoryTarget(
        meeting_id="mtg_" + "0" * 26,
        meeting_series_id=None,
        title_key=normalized_meeting_title("Weekly OAC"),
        window=history_window(START, NOW),
        entity_ids=frozenset(),
        emails=frozenset(),
    )
    with unit_of_work(scene.engine)() as unit:
        rows = unit.meetings.context_history_candidates(scene.principal_id, [target])
    assert [row.occurrence.meeting_id for row in rows] == [same, non_ascii]


def test_one_meeting_costs_the_same_history_statements_as_ten(scene: Scene) -> None:
    targets = []
    for n in range(10):
        _meeting(scene, f"b{n}-past", f"Topic {n}", 1, emails=(A,), notes_markdown="n")
        targets.append(_meeting(scene, f"b{n}", f"Topic {n}", 0, emails=(A,)))
    with _statements(scene.engine) as one:
        assert scene.read(targets[:1]).meetings[0].history.occurrences_total == 1
    with _statements(scene.engine) as ten:
        answer = scene.read(targets)
    assert all(m.history.occurrences_total == 1 for m in answer.meetings)
    history_one = [s for s, _ in one if "history_meetings" in s or "meeting_note_versions" in s]
    history_ten = [s for s, _ in ten if "history_meetings" in s or "meeting_note_versions" in s]
    # The inputs read the note heads too (one statement); then the candidates and the heads.
    assert len(history_one) == len(history_ten) == 3
    assert len(one) == len(ten)


_TABLE: Final = re.compile(r"(?:FROM|JOIN) knowledge\.(\w+)(?: AS (\w+))?")


def test_both_history_statements_reach_the_partition_for_every_table(scene: Scene) -> None:
    _meeting(scene, "g1", "Weekly OAC", 1, emails=(A,), notes_markdown="x", prep_markdown="y")
    target = _meeting(scene, "g0", "Weekly OAC", 0, emails=(A,))
    with _statements(scene.engine) as seen:
        assert scene.read([target]).meetings[0].history.occurrences_total == 1
    history = [
        (s, p) for s, p in seen if "history_meetings" in s or ("UNION ALL" in s and "prep" in s)
    ]
    assert len(history) == 2
    for statement, parameters in history:
        named = _TABLE.findall(statement)
        assert named, statement
        occurrences = [alias or table for table, alias in named]
        assert len(occurrences) == len(set(occurrences)), statement
        for table, alias in named:
            reference = alias or f"knowledge.{table}"
            assert re.search(rf"(?<![\w.]){re.escape(reference)}\.principal_id\b", statement), (
                reference,
                statement,
            )
        assert scene.principal_id in parameters.values(), statement
        # Metadata only: no note or prep text is selected, only its length.
        assert "content_markdown" not in re.sub(r"char_length\([^)]*\)", "", statement)
