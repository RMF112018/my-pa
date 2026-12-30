"""Reads that answer only what was readable before a cutoff, on PostgreSQL.

The mail goes in through the real parser, handler and lifecycle, so the clocks under test
are the ones the import itself writes. Every value is synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, delete, insert, select, text

from my_pa.application.communications_exports import Export, reconcile_range
from my_pa.application.communications_search import (
    HISTORICAL_VERSION_UNAVAILABLE,
    CommunicationsReads,
    CoverageRequest,
    ReadRequest,
    SearchAnswer,
    SearchRequest,
    coverage_payload,
    read_payload,
    search_payload,
)
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.errors import ConflictError, InvalidRequestError
from my_pa.bootstrap.communications_ingest import parse_for_ingestion
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from my_pa.infrastructure.persistence.ingestion import SqlIngestionRepository
from my_pa.infrastructure.persistence.tables import communication_messages, meeting_notebook_reads
from tests.database import test_meeting_record as meetings
from tests.database.test_communications_ingestion_application import DIRECTORY, P, Scene
from tests.database.test_meeting_record import RECORD, V1_ONE, V1_TWO, World
from tests.fixtures.communications_evidence import synthetic as s

pytestmark = pytest.mark.database

world = meetings.world

TICK: Final = timedelta(microseconds=1)
FROM: Final = datetime(2026, 11, 17, 5, tzinfo=UTC)
END: Final = datetime(2026, 11, 18, 4, 59, 59, tzinfo=UTC)
#: 437 messages arrive in time and 41 more, in 31 of their conversations, come late.
EARLY, LATE = 437, 41


def _z(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _record(n: int, *, thread: int | None = None, day: int = 17, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    at = _z(datetime(2026, 11, day, 6, tzinfo=UTC) + timedelta(seconds=n))
    record = s.message(n, selected=at, subject=f"Synthetic matter {n}", **more)
    record["conversation_id"] = f"conv-{n if thread is None else thread:04}"
    return record


def _derived(record: dict[str, Any], words: str) -> dict[str, Any]:
    digest = meetings._digest(words.encode())
    record["body_derived_plain_text"] = {"derived": True, "text": words, "sha256": digest}
    return record


def _file(records: list[dict[str, Any]], *, start: datetime = FROM, end: datetime = END) -> bytes:
    hours = round((end - start) / timedelta(hours=1))
    return s.encode(s.publication(records, s.window(_z(start), _z(end), hours, "weekday")))


class Mail:
    def __init__(self, engine: Engine) -> None:
        self.scene = Scene(engine)

    def put(self, name: str, data: bytes) -> datetime:
        """One import of one file; the moment its run ended."""
        self.scene.store.put(f"{DIRECTORY}/{name}-comms.json", data)
        self.scene.backfill()
        return self.scene.now

    def reads(self) -> CommunicationsReads:
        return CommunicationsReads(unit_of_work=self.scene.unit, clock=lambda: self.scene.now)

    def everything(self, **fields: Any) -> tuple[list[str], SearchAnswer]:  # noqa: ANN401
        """Every result of a search, page by page, and its first answer."""
        fields = {"collapse": "none", "limit": 50} | fields
        first = answer = self.reads().search(P, SearchRequest(**fields))
        found = [one.message_id for one in answer.results]
        while answer.next_cursor is not None:
            answer = self.reads().search(P, SearchRequest(**fields, cursor=answer.next_cursor))
            found += [one.message_id for one in answer.results]
        return found, first

    def id_of(self, n: int) -> str:
        named = select(communication_messages.c.message_id).where(
            communication_messages.c.identity_value == f"<synthetic-{n:04d}@example.invalid>"
        )
        with self.scene.engine.connect() as connection:
            return str(connection.execute(named).scalar_one())


@pytest.fixture
def mail(migrated_engine: Engine) -> Mail:
    return Mail(migrated_engine)


def _not_loaded(*_: object) -> None:
    raise AssertionError("a search loaded the full records")


def test_what_came_late_is_in_no_answer_before_its_cutoff(
    mail: Mail, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _file([_record(n) for n in range(EARLY)])
    proven = mail.put("a", first)
    late = [_record(1000 + n, thread=n % 31) for n in range(LATE)]
    # The second export ends later and repeats 20 messages. The stored text is now its: of
    # ten the same body, and of ten a text the producer derived otherwise.
    again = _file(
        [_record(n) if n < 10 else _derived(_record(n), "Other words.") for n in range(20)] + late,
        end=END + timedelta(hours=1),
    )
    mail.put("b", again)
    cutoff = proven + TICK

    now, plain = mail.everything()
    assert len(now) == len(set(now)) == EARLY + LATE
    assert "as_known" not in search_payload(plain)
    known, answer = mail.everything(known_before=cutoff)
    assert len(known) == len(set(known)) == EARLY - 10
    assert not {mail.id_of(1000 + n) for n in range(3)} & set(known)
    assert answer.as_known is not None
    assert (answer.as_known.text_unavailable, dict(answer.as_known.batches)) == (
        10,
        {"after_cutoff": 1, "before_cutoff": 1},
    )
    assert all(one.status is None for one in answer.results)
    # A search names those of its page whose text is stored from the later copy.
    same = {mail.id_of(n) for n in range(10)}
    named: set[str] = set()
    # Only the origin of each text is looked up: the full records are not loaded for it.
    monkeypatch.setattr(SqlCommunicationsRepository, "list_messages", _not_loaded)
    fields: dict[str, Any] = {"collapse": "none", "limit": 50, "known_before": cutoff}
    page = mail.reads().search(P, SearchRequest(**fields))
    while True:
        block = search_payload(page)["as_known"]
        assert isinstance(block, dict)
        here = set(block["text_by_digest"])
        assert here == same & {one.message_id for one in page.results}
        named |= here
        if page.next_cursor is None:
            break
        page = mail.reads().search(P, SearchRequest(**fields, cursor=page.next_cursor))
    assert named == same
    monkeypatch.undo()
    # The same cutoff to the microsecond: at the moment of proof it is not proven before.
    assert mail.everything(known_before=proven)[0] == []

    asked = [mail.id_of(300), mail.id_of(13), mail.id_of(1000), mail.id_of(3)]
    read = read_payload(mail.reads().read(P, ReadRequest(message_ids=asked, known_before=cutoff)))
    messages, block = read["messages"], read["as_known"]
    assert isinstance(messages, list)
    assert isinstance(block, dict)
    assert {one["message_id"] for one in messages} == {asked[0], asked[3]}
    assert block["text_by_digest"] == [asked[3]]  # the same body, stored from the later copy
    assert block["as_of_now"] == ["flags", "identifiers", "search_text_version"]
    replaced, later = block["withheld"]
    # The text of the first export was replaced: the export's own record is named instead.
    assert (replaced["message_id"], replaced["reason"]) == (
        asked[1],
        HISTORICAL_VERSION_UNAVAILABLE,
    )
    assert replaced["exports"] == [{"file_sha256": meetings._digest(first), "record_ordinal": 13}]
    assert later == {"message_id": asked[2], "reason": "after_cutoff", "exports": []}
    assert read["not_found"] == []
    assert "as_known" not in read_payload(mail.reads().read(P, ReadRequest(message_ids=asked)))

    # Both files together: nothing twice, and the ten texts are back. When the second file
    # was first readable nobody knows, so what only it holds is open.
    exports = [
        Export(meetings._digest(data), publication)
        for data in (first, again)
        if (publication := parse_for_ingestion(data).publication) is not None
    ]
    with mail.scene.unit() as unit:
        ledger = reconcile_range(unit, P, exports, start=FROM, end=END, cutoff=cutoff)
        without = reconcile_range(unit, P, exports[1:], start=FROM, end=END, cutoff=cutoff)
        stored = reconcile_range(unit, P, exports[:1], start=FROM, end=END, cutoff=cutoff)
    assert ledger.messages == {"from_export": 10, "native": EARLY - 10, "unproven": LATE}
    assert (ledger.conversations, ledger.complete) == (EARLY, False)
    assert without.messages == {"native": EARLY - 10, "unproven": LATE + 10}
    assert stored.messages == {"after_cutoff": LATE, "from_export": 10, "native": EARLY - 10}
    assert (stored.conversations, stored.complete) == (EARLY, True)


def test_a_thread_read_and_its_cursor_keep_to_the_cutoff(mail: Mail) -> None:
    proven = mail.put("a", _file([_record(n, thread=1) for n in range(30)]))
    mail.put("b", _file([_record(100 + n, thread=1) for n in range(5)]))
    request: dict[str, Any] = {"conversation_id": "conv-0001", "known_before": proven + TICK}
    first = mail.reads().read(P, ReadRequest(**request))
    assert (len(first.messages), first.next_cursor is None) == (25, False)
    rest = mail.reads().read(P, ReadRequest(**request, cursor=first.next_cursor))
    assert len(rest.messages) == 5
    assert rest.as_known is not None
    assert [one.reason for one in rest.as_known.withheld] == ["after_cutoff"] * 5
    with pytest.raises(ConflictError):  # a cursor never goes on under another cutoff
        mail.reads().read(P, ReadRequest(conversation_id="conv-0001", cursor=first.next_cursor))


def test_a_batch_committed_during_the_read_is_not_in_it(
    mail: Mail, monkeypatch: pytest.MonkeyPatch
) -> None:
    proven = mail.put("a", _file([_record(n) for n in range(3)]))
    late = _file([_record(10 + n) for n in range(4)], start=END, end=END + timedelta(hours=5))
    clocks, puts = SqlIngestionRepository.list_snapshot_clocks, iter([late])

    def and_an_import(*args: Any) -> Any:  # noqa: ANN401
        found = clocks(*args)
        if (data := next(puts, None)) is not None:
            mail.put("b", data)
        return found

    monkeypatch.setattr(SqlIngestionRepository, "list_snapshot_clocks", and_an_import)
    asked: dict[str, Any] = {"from_utc": FROM, "to_utc": END + timedelta(hours=5)}
    found, answer = mail.everything(known_before=proven + TICK, **asked)
    assert (len(found), answer.coverage.state) == (3, "partial")
    assert len(mail.everything()[0]) == 7  # it was committed

    # The comparison with the exports reads the coverage the same way.
    puts = iter([_file([], start=FROM - timedelta(hours=9), end=FROM)])
    with mail.scene.unit() as unit:
        early = FROM - timedelta(hours=9)
        ledger = reconcile_range(unit, P, [], start=early, end=END, cutoff=mail.scene.now)
    assert not ledger.range_covered


def test_a_later_copy_of_a_message_adds_nothing_before_the_cutoff(mail: Mail) -> None:
    first = _file([_record(1)])
    proven = mail.put("a", first)
    later = _record(1, folder="sent")
    later["cc"] = s.field([s.person("charlie@example.invalid")])
    mail.put("b", _file([later], end=END + timedelta(hours=1)))
    before: dict[str, Any] = {"known_before": proven + TICK}
    one = mail.id_of(1)

    def lanes(**fields: Any) -> list[str]:  # noqa: ANN401
        (found,) = mail.reads().search(P, SearchRequest(**fields)).results
        return [lane.folder_role for lane in found.lanes]

    assert (lanes(), lanes(**before)) == (["inbox", "sent"], ["inbox"])
    for asked in ({"participants": ["charlie@example.invalid"]}, {"folder_role": "sent"}):
        assert mail.everything(**asked)[0] == [one]
        assert mail.everything(**asked, **before)[0] == []
    (now,) = mail.reads().read(P, ReadRequest([one])).messages
    (then,) = mail.reads().read(P, ReadRequest([one], **before)).messages
    addresses = [{who.address for who in read.participants} for read in (now, then)]
    assert addresses[0] - addresses[1] == {"charlie@example.invalid"}
    assert (now.observations.count, then.observations.count) == (2, 1)
    assert now.latest_snapshot_id == now.text_snapshot_id != now.first_snapshot_id
    # What it rests on is the first copy, not the one its text is stored from now.
    assert then.latest_snapshot_id == then.text_snapshot_id == now.first_snapshot_id
    assert then.coverage.snapshot_id == now.first_snapshot_id
    assert then.search_text == now.search_text
    CommunicationsRestatus(unit_of_work=mail.scene.unit).restatus(P)
    assert mail.reads().read(P, ReadRequest([one])).messages[0].status is not None
    assert mail.reads().read(P, ReadRequest([one], **before)).messages[0].status is None


@pytest.mark.parametrize("what", ["cut", "unique", "derived", "nothing"])
def test_a_later_copy_proves_the_text_only_when_it_is_the_same(mail: Mail, what: str) -> None:
    first, later = _record(1), _record(1)
    if what == "cut":  # the same digest, and the first copy said that its body was cut
        first["body"]["body_completeness"] = "truncated_unknown"
    elif what == "unique":
        later["unique_body"] = s.body("<p>A part.</p>", "html")
    elif what == "derived":
        later = _derived(later, "Other words.")
    proven = mail.put("a", _file([first]))
    mail.put("b", _file([later], end=END + timedelta(hours=1)))
    before: dict[str, Any] = {"known_before": proven + TICK}
    answer = mail.reads().read(P, ReadRequest([mail.id_of(1)], **before))
    assert answer.as_known is not None
    withheld = [one.reason for one in answer.as_known.withheld]
    known = what == "nothing"
    assert withheld == ([] if known else [HISTORICAL_VERSION_UNAVAILABLE])
    assert len(mail.everything(**before)[0]) == len(answer.messages) == int(known)


def test_late_coverage_does_not_complete_the_comparison(mail: Mail) -> None:
    proven = mail.put("a", _file([_record(1)]))
    day = timedelta(days=1)
    mail.put("b", _file([_record(2, day=18)], start=FROM + day, end=END + day))
    with mail.scene.unit() as unit:
        ledger = reconcile_range(unit, P, [], start=FROM, end=END + day, cutoff=proven + TICK)
        now = reconcile_range(unit, P, [], start=FROM, end=END + day, cutoff=mail.scene.now + TICK)
    assert (ledger.range_covered, ledger.complete) == (False, False)
    assert (now.range_covered, now.complete) == (True, True)


def test_a_run_that_never_ended_proves_nothing_until_a_later_one_does(
    mail: Mail, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_: object, **__: object) -> None:
        raise RuntimeError("the process stopped here")

    data = _file([_record(n) for n in range(3)])
    with monkeypatch.context() as patched:
        patched.setattr(SqlIngestionRepository, "finish_run", crash)
        with pytest.raises(RuntimeError, match="stopped here"):
            mail.put("a", data)
    stored = mail.scene.counts()
    after = mail.scene.now + timedelta(hours=1)
    assert len(mail.everything()[0]) == 3  # stored, and readable now
    found, answer = mail.everything(known_before=after)
    assert found == []
    assert answer.as_known is not None
    assert answer.as_known.batches == {"unproven": 1}
    # It is left out and named, in each of the three answers.
    (batch,) = answer.as_known.unproven
    read = mail.reads().read(P, ReadRequest([mail.id_of(1)], known_before=after))
    asked = CoverageRequest(from_utc=FROM, to_utc=END, known_before=after)
    for payload in (
        search_payload(answer),
        read_payload(read),
        coverage_payload(mail.reads().coverage(P, asked)),
    ):
        block = payload["as_known"]
        assert isinstance(block, dict)
        assert block["unproven_batches"] == [batch]
    # The next run finds the batch there: no row twice, and from then on it is proven.
    mail.scene.now = after
    mail.scene.backfill()
    replayed = mail.scene.counts()
    assert {k: v for k, v in replayed.items() if k.startswith("comm")} == {
        k: v for k, v in stored.items() if k.startswith("comm")
    }
    assert mail.everything(known_before=after)[0] == []
    found, answer = mail.everything(known_before=mail.scene.now)
    assert answer.as_known is not None
    assert (len(found), answer.as_known.unproven) == (3, ())


def test_a_corrected_body_never_replaces_the_stored_one(mail: Mail) -> None:
    proven = mail.put("a", _file([_record(1)]))
    changed = _file([_record(1, content="<p>Another body.</p>")], end=END + timedelta(hours=2))
    mail.put("b", changed)
    answer = mail.reads().read(P, ReadRequest([mail.id_of(1)], known_before=proven + TICK))
    (message,) = answer.messages
    assert "Another" not in str(message.search_text)
    assert message.flags.identity_conflict  # and the disagreement is said
    publication = parse_for_ingestion(changed).publication
    assert publication is not None
    exports = [Export("f" * 64, publication, readable_by=proven)]
    with mail.scene.unit() as unit:
        ledger = reconcile_range(unit, P, exports, start=FROM, end=END, cutoff=proven + TICK)
    assert (dict(ledger.messages), ledger.complete) == ({"conflict": 1}, False)


def test_coverage_before_a_cutoff_stops_at_the_hole(mail: Mail) -> None:
    day = timedelta(days=1)
    mail.put("a", _file([_record(1)]))
    third = [_record(3, day=19)]
    proven = mail.put("c", _file(third, start=FROM + 2 * day, end=END + 2 * day))
    second = [_record(2, day=18)]
    mail.put("b", _file(second, start=FROM + day, end=END + day))  # the hole, filled late
    asked: dict[str, Any] = {"from_utc": FROM, "to_utc": END + 2 * day}
    whole = mail.reads().coverage(P, CoverageRequest(**asked))
    assert (whole.coverage.state, whole.as_known) == ("complete", None)
    known = mail.reads().coverage(P, CoverageRequest(**asked, known_before=proven + TICK))
    assert (known.coverage.state, known.coverage.gaps_total) == ("partial", 1)
    block = coverage_payload(known)["as_known"]
    assert isinstance(block, dict)
    assert block["complete_through"] == _z(END).replace("Z", ".000Z")
    delays = block["batch_delays"]
    assert [one["eligibility"] for one in delays] == [
        "before_cutoff",
        "before_cutoff",
        "after_cutoff",
    ]
    assert all(one["seconds"]["recorded_to_proven"] > 0 for one in delays)
    assert delays[0]["not_recorded"] == ["export_finalized", "export_durable"]


def test_a_status_is_not_filtered_before_a_cutoff(mail: Mail) -> None:
    with pytest.raises(InvalidRequestError):
        mail.reads().search(P, SearchRequest(status=["resolved"], known_before=FROM))
    with pytest.raises(InvalidRequestError):
        mail.reads().search(P, SearchRequest(known_before=datetime(2026, 11, 20)))


# --- the Meeting record ----------------------------------------------------------------------


def test_a_meeting_record_before_a_cutoff(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    hour = timedelta(hours=1)
    start = meetings.NOW
    held = world.meeting(notes="First notes")
    path = world.put("a/transcript.md", V1_ONE)
    world.attach(held, path, V1_ONE)
    empty = world.meeting()
    cancelled = world.meeting()
    monkeypatch.setattr(meetings, "NOW", start + hour)
    world.write_notes(held, "Second notes")
    world.attach(held, world.put("a/two.md", V1_TWO), V1_TWO)
    world.write_notes(empty, "Written later")
    world.ok(
        "meetings.update",
        {
            "meeting_id": cancelled,
            "expected_version": 1,
            "idempotency_key": "synthetic-cancel",
            "status": "cancelled",
        },
    )

    ids = [held, empty, cancelled]

    def known(before: datetime, **more: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        said = {"meeting_ids": ids, "known_before": before.isoformat(), **more}
        found = world.ok(RECORD, said)["meetings"]
        assert isinstance(found, list)
        return found

    first, second, third = known(start + hour)  # exactly at the later writes: not before
    assert first["notes"]["text"] == "First notes"
    assert (first["transcript"]["version_number"], first["transcript"]["text"]) == (
        1,
        V1_ONE.decode(),
    )
    assert first["availability"]["state"] == "ready"
    assert first["availability"]["later_versions"] == {"notes": 1, "transcripts": 1}
    assert (second["notes"], second["availability"]["state"]) == (None, "after_cutoff")
    # It was changed since, so what its schedule said before is not known.
    assert third["availability"]["state"] == "cancelled"
    assert third["availability"]["schedule"]["as_known"] is False

    first, second, _ = known(start + hour + TICK)
    assert first["notes"]["text"] == "Second notes"
    assert first["transcript"]["text"] == V1_TWO.decode()
    assert second["availability"]["state"] == "notes_only"
    assert [one["notes"] for one in known(start)] == [None, None, None]

    # Page by page, the older transcript is whole; without a cutoff nothing is added.
    pages, offset = "", 0
    while offset is not None:
        page = known(start + hour, transcript_offset=offset, transcript_limit=40)[0]["transcript"]
        pages, offset = pages + page["text"], page["next_offset"]
    assert pages == V1_ONE.decode()
    plain = world.ok(RECORD, {"meeting_ids": ids})["meetings"]
    assert all("availability" not in one for one in plain)
    assert plain[0]["transcript"]["version_number"] == 2
    refused = world.refused(RECORD, {"meeting_ids": ids, "known_before": "2026-12-04T15:00:00"})
    assert refused == ("invalid_request", ["known_before"])


def test_a_meeting_with_nothing_says_whom_to_ask(world: World) -> None:
    meeting = world.meeting()
    before = {"meeting_ids": [meeting], "known_before": "2026-12-04T15:00:01Z"}
    (one,) = world.ok(RECORD, before)["meetings"]
    assert one["availability"]["state"] == "nothing_recorded"
    assert one["availability"]["next_probe"]
    assert one["availability"]["pending_handwriting"] == 0


def test_only_the_newest_reading_of_a_notebook_can_be_pending(world: World) -> None:
    """N2: a second round of handwriting makes the first reading stale, also an added one."""
    meeting = world.meeting()
    later = datetime(2026, 12, 5, 15, tzinfo=UTC)
    first = _read_of(world, meeting, "appended") | {"status": "stale"}
    second = _read_of(world, meeting, "pending") | {
        "read_id": "nbrd_aaaa0002aaaa0002",
        "version": 2,
        "ink_set_sha256": "c" * 64,  # written on since: other ink
        "created_at": later,
        "updated_at": later,
    }
    added = {
        name: value
        for name, value in _read_of(world, meeting, "appended").items()
        if name == "status" or name.startswith("appended_")
    }

    def pending(rows: list[dict[str, Any]], known_before: str) -> int:
        return _pending(world, meeting, rows, known_before)

    before, after = "2026-12-05T00:00:00Z", "2026-12-06T00:00:00Z"
    assert pending([first, second], after) == 1  # the new handwriting
    assert pending([first, second], before) == 0  # the first was added, though stale now
    assert pending([first, second | added], after) == 0
    # The first was never added: pending until the second reading, which holds its ink too.
    bare = _read_of(world, meeting, "stale")
    assert pending([bare, second | added], before) == 1
    assert pending([bare, second | added], after) == 0


def _pending(world: World, meeting: str, rows: list[dict[str, Any]], known_before: str) -> int:
    with world.engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(delete(meeting_notebook_reads))
        for row in rows:
            connection.execute(insert(meeting_notebook_reads).values(row))
    asked = {"meeting_ids": [meeting], "known_before": known_before}
    (one,) = world.ok(RECORD, asked)["meetings"]
    return int(one["availability"]["pending_handwriting"])


_BEFORE, _AFTER = "2026-12-05T00:00:00Z", "2026-12-06T00:00:00Z"


def _second(world: World, meeting: str, status: str, **more: Any) -> dict[str, Any]:  # noqa: ANN401
    later = datetime(2026, 12, 5, 15, tzinfo=UTC)
    return (
        _read_of(world, meeting, status)
        | {"read_id": "nbrd_aaaa0002aaaa0002", "created_at": later, "updated_at": later}
        | more
    )


def test_another_owners_reading_hides_none_of_mine(world: World) -> None:
    """REVIEW-R03 P3: the newer reading must be of the same owner."""
    meeting = world.meeting()
    mine = _read_of(world, meeting, "stale")
    for more in ({"version": 2}, {"remote_path": "/Synthetic/two"}):
        for status in ("pending", "appended"):
            newer = _second(world, meeting, status, **more)
            assert _pending(world, meeting, [mine, newer], _AFTER) == (status == "pending")
            theirs = newer | {"principal_id": "prn_" + "0" * 32}
            assert _pending(world, meeting, [mine, theirs], _AFTER) == 1
            assert _pending(world, meeting, [theirs], _AFTER) == 0


def test_a_moved_notebook_does_not_stay_pending_under_its_old_path(world: World) -> None:
    meeting = world.meeting()
    moved = {"remote_path": "/Synthetic/two"}
    old = _read_of(world, meeting, "pending")
    # Moved and written on; or uploaded anew with the same ink.
    same_document = moved | {"ink_set_sha256": "c" * 64}
    same_ink = moved | {"document_id": "another-document"}
    for more in (same_document, same_ink):
        for status, left in (("appended", 0), ("pending", 1), ("failed", 1)):
            rows = [old, _second(world, meeting, status, **more)]
            assert _pending(world, meeting, rows, _AFTER) == left, (more, status)
            assert _pending(world, meeting, rows, _BEFORE) == 1  # not moved yet
    # The same ink is in the notes from the other path, whichever was read first.
    first = _read_of(world, meeting, "appended") | same_ink
    late = _second(world, meeting, "pending")
    assert _pending(world, meeting, [first, late], _AFTER) == 0
    # More was written since: that ink was read nowhere else.
    more_ink = late | {"ink_set_sha256": "c" * 64}
    assert _pending(world, meeting, [first, more_ink], _AFTER) == 1
    # Two notebooks, each with ink of its own, are two, however often one was read.
    other = _second(world, meeting, "pending", **same_document, document_id="another-document")
    assert _pending(world, meeting, [old, other | {"version": 2}], _AFTER) == 2
    added = _second(world, meeting, "appended", **same_document, document_id="another-document")
    assert _pending(world, meeting, [old, added], _AFTER) == 1
    # The same ink filed under another Meeting is in that one's notes, not in these.
    elsewhere = _second(world, world.meeting(), "appended", **same_ink)
    assert _pending(world, meeting, [old, elsewhere], _AFTER) == 1


def test_a_copy_written_anew_does_not_hide_the_ink_of_the_first_notebook(world: World) -> None:
    """REVIEW-R04 Q1: what a path held once hides nothing when it holds other ink now."""
    meeting = world.meeting()
    first = _read_of(world, meeting, "pending")
    copy = {"remote_path": "/Synthetic/two", "document_id": "another-document"}
    copied = _second(world, meeting, "stale", **copy)
    later = datetime(2026, 12, 7, 15, tzinfo=UTC)
    anew = {"read_id": "nbrd_aaaa0003aaaa0003", "version": 2, "ink_set_sha256": "c" * 64}
    anew |= {"created_at": later, "updated_at": later}
    end = "2026-12-08T00:00:00Z"
    for status, left in (("appended", 1), ("pending", 2)):
        rows = [first, copied, _second(world, meeting, status, **copy) | anew]
        assert _pending(world, meeting, rows, end) == left
        assert _pending(world, meeting, rows, _AFTER) == 1  # the copy still held the same ink
    # Moved, not copied: the newest reading under the new path is of the same document.
    moved = {"remote_path": "/Synthetic/two"}
    rows = [first, _second(world, meeting, "stale", **moved)]
    rows.append(_second(world, meeting, "appended", **moved) | anew)
    assert _pending(world, meeting, rows, end) == 0
    # A third notebook read more often says nothing about the one that was moved.
    third = {"remote_path": "/Synthetic/three", "document_id": "a-third-document"}
    rows = [first, _second(world, meeting, "pending", **moved)]
    rows.append(_second(world, meeting, "appended", **third) | anew | {"version": 5})
    assert _pending(world, meeting, rows, end) == 1
    # The copy's ink was added before it was replaced: it is in the notes.
    added = _second(world, meeting, "appended", **copy) | {"status": "stale"}
    rows = [first, added, _second(world, meeting, "appended", **copy) | anew]
    assert _pending(world, meeting, rows, end) == 0
    # Another owner's reading of that path is not the newest of mine.
    theirs = _second(world, meeting, "pending", **copy) | anew
    theirs |= {"principal_id": "prn_" + "0" * 32}
    assert _pending(world, meeting, [first, copied, theirs], end) == 1


def test_a_document_added_under_its_new_path_leaves_nothing_pending_behind(world: World) -> None:
    """REVIEW-R05 R1: also when that path was given a new document since."""
    meeting = world.meeting()
    first = _read_of(world, meeting, "pending")
    moved = {"remote_path": "/Synthetic/two", "ink_set_sha256": "b" * 64}
    rebuilt = moved | {"read_id": "nbrd_aaaa0003aaaa0003", "version": 2}
    rebuilt |= {"document_id": "a-rebuilt-document", "ink_set_sha256": "c" * 64}
    later = datetime(2026, 12, 7, 15, tzinfo=UTC)
    rebuilt |= {"created_at": later, "updated_at": later}
    last = _second(world, meeting, "appended", **moved) | rebuilt
    end = "2026-12-08T00:00:00Z"
    added = _second(world, meeting, "appended", **moved) | {"status": "stale"}
    assert _pending(world, meeting, [first, added, last], end) == 0
    # Not added, nobody can tell that its ink went on: it is counted.
    unread = _second(world, meeting, "stale", **moved)
    assert _pending(world, meeting, [first, unread, last], end) == 1
    # An earlier reading of the document says nothing about ink that came after it.
    early = datetime(2026, 12, 3, 15, tzinfo=UTC)
    before = added | {"created_at": early, "updated_at": early}
    assert _pending(world, meeting, [first, before, last], end) == 1
    # Nor does one of another document, another Meeting's or another owner's.
    for other in (
        {"document_id": "another-document"},
        {"meeting_id": world.meeting()},
        {"principal_id": "prn_" + "0" * 32},
    ):
        assert _pending(world, meeting, [first, added | other, last], end) == 1, other


def test_a_reading_at_the_instant_is_not_yet_the_newest_of_its_path(world: World) -> None:
    """REVIEW-R05 R4: at the instant it is not known; a microsecond before, it is."""
    meeting = world.meeting()
    copy = {"remote_path": "/Synthetic/two", "document_id": "another-document"}
    at = datetime(2026, 12, 7, 15, tzinfo=UTC)
    anew = {"read_id": "nbrd_aaaa0003aaaa0003", "version": 2, "ink_set_sha256": "c" * 64}
    rows = [_read_of(world, meeting, "pending"), _second(world, meeting, "stale", **copy)]
    rows.append(_second(world, meeting, "pending", **copy) | anew)
    rows[-1] |= {"created_at": at, "updated_at": at}
    for moment, left in (
        ("2026-12-07T14:59:59.999999Z", 1),
        ("2026-12-07T15:00:00Z", 1),
        ("2026-12-07T15:00:00.000001Z", 2),
    ):
        assert _pending(world, meeting, rows, moment) == left, moment


def test_two_readings_of_one_path_never_hide_each_other(world: World) -> None:
    """REVIEW-R04 Q1: the later version may have the earlier time when a clock was set back."""
    meeting = world.meeting()
    first = _second(world, meeting, "stale")
    second = _read_of(world, meeting, "pending") | {"read_id": "nbrd_aaaa0003aaaa0003"}
    assert first["created_at"] > second["created_at"]
    assert _pending(world, meeting, [first, second | {"version": 2}], _AFTER) == 1


def test_the_text_of_another_owners_message_is_not_looked_up(mail: Mail) -> None:
    """REVIEW-R04 Q5."""
    mail.put("a", _file([_record(1), _record(2)]))
    with mail.scene.engine.connect() as connection:
        rows = connection.execute(
            select(
                communication_messages.c.principal_id,
                communication_messages.c.message_id,
                communication_messages.c.text_snapshot_id,
            )
        ).all()
        assert rows
        found = SqlCommunicationsRepository(connection).text_snapshots
        ids = [row.message_id for row in rows]
        mine = rows[0].principal_id
        assert found(mine, ids) == {row.message_id: row.text_snapshot_id for row in rows}
        assert found("prn_" + "0" * 32, ids) == {}


def _read_of(world: World, meeting: str, status: str) -> dict[str, Any]:
    at = datetime(2026, 12, 4, 15, tzinfo=UTC)
    read: dict[str, Any] = {
        "read_id": "nbrd_aaaa0001aaaa0001",
        "principal_id": world.mine,
        "meeting_id": meeting,
        "remote_path": "/Synthetic/one",
        "notebook_name": "one",
        "version": 1,
        "status": status,
        "ink_set_sha256": "a" * 64,
        "ink_pages": [1],
        "page_count": 2,
        "document_id": "synthetic-document",
        "annotations_sha256": "b" * 64,
        "created_at": at,
        "updated_at": at,
    }
    if status == "appended":
        read |= {
            "appended_transcription_id": "nbtx_aaaa0001aaaa0001",
            "appended_first_page": 1,
            "appended_page_count": 1,
            "appended_at": at,
        }
    return read


@pytest.mark.parametrize("status", ["pending", "transcribed", "failed", "stale", "appended"])
def test_handwriting_that_did_not_reach_the_notes_is_said(world: World, status: str) -> None:
    meeting = world.meeting()
    with world.engine.begin() as connection:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        connection.execute(insert(meeting_notebook_reads).values(_read_of(world, meeting, status)))
    before = {"meeting_ids": [meeting], "known_before": "2026-12-04T15:00:01Z"}
    (one,) = world.ok(RECORD, before)["meetings"]
    said = one["availability"]
    expected = ("nothing_recorded", 0) if status == "appended" else ("handwriting_pending", 1)
    assert (said["state"], said["pending_handwriting"]) == expected
