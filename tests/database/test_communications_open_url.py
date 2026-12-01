"""WP-OPENURL: `communications.read`'s `open_url` on PostgreSQL.

The `database` tier, on a disposable head-migrated clone, through
`CommunicationsReads` over the real unit of work and the real
`list_open_provider_ids` statement. Proved here: one item answers the exact,
quoted Outlook on the web link; of several items the one whose newest
observation's snapshot was first seen last wins, and an equal time falls to
the lowest item id; an item seen only through a retired fixture source is
excluded; a non-REST id and a message with no item answer null; the choice is
one statement per read, whatever the number of messages. Run under both the
`C` and the `en_US.UTF-8` collation. Every value is synthetic.
"""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Final

import pytest
from sqlalchemy import Connection, Engine, event

from my_pa.application.communications_search import (
    OUTLOOK_OPEN_URL_BASE,
    OUTLOOK_OPEN_URL_SUFFIX,
    ReadRequest,
)
from my_pa.contracts.ports import (
    CommunicationMailboxItemRecord,
    CommunicationObservationRecord,
    IngestConsumer,
    IngestSnapshotRecord,
    IngestSnapshotStatus,
    IngestSourceRecord,
)
from my_pa.infrastructure.persistence.tables import smoke_fixture_retirements
from tests.database.communications_search_world import (
    NOW,
    P,
    World,
    at,
    reads,
    unit_of_work,
)

pytestmark = pytest.mark.database

FIRST_SEEN: Final = NOW  # what `World.snapshot` stamps
LATER: Final = NOW + timedelta(hours=1)
EARLIER: Final = NOW - timedelta(hours=1)
#: Each extra observation its own record ordinal (unique per snapshot).
_ORDINALS: Final = itertools.count(500)


def _link(encoded_ews_id: str) -> str:
    """The expected link for an id written out by hand in its encoded EWS form."""
    return OUTLOOK_OPEN_URL_BASE + encoded_ews_id + OUTLOOK_OPEN_URL_SUFFIX


def _read(engine: Engine, *message_ids: str) -> dict[str, str | None]:
    answer = reads(engine).read(P, ReadRequest(message_ids=list(message_ids)))
    return {message.message_id: message.open_url for message in answer.messages}


def _source(world: World, tag: str) -> str:
    source_id = f"isrc_open{tag}source"
    with unit_of_work(world.engine)() as unit:
        unit.ingestion.insert_source(
            world.principal_id,
            IngestSourceRecord(
                ingest_source_id=source_id,
                consumer=IngestConsumer.COMMUNICATIONS_EVIDENCE_V2,
                workspace_id="mcp",
                path_prefix=f"My PA/Daily Intelligence/open-{tag}/",
                file_pattern="*-comms.json",
                enabled=True,
                admitted_at=NOW,
            ),
        )
    return source_id


def _snapshot(world: World, name: str, first_seen_at: datetime, source_id: str = "") -> str:
    snapshot_id = f"isnp_open{name}"
    with unit_of_work(world.engine)() as unit:
        unit.ingestion.insert_snapshot(
            world.principal_id,
            IngestSnapshotRecord(
                snapshot_id=snapshot_id,
                ingest_source_id=source_id or world.source_id,
                file_sha256=hashlib.sha256(snapshot_id.encode()).hexdigest(),
                byte_count=1024,
                observed_version_token=None,
                first_seen_at=first_seen_at,
            ),
        )
        unit.ingestion.finalize_snapshot(
            world.principal_id,
            snapshot_id,
            status=IngestSnapshotStatus.INGESTED,
            rejection_code=None,
            parser_version="evidence_v2-1.0",
        )
    return snapshot_id


def _item(
    world: World,
    message_id: str,
    item_id: str,
    provider_id: str,
    snapshots: list[str],
    *,
    folder_role: str = "inbox",
) -> None:
    """Another mailbox item of the message, observed once in each of `snapshots`."""
    with unit_of_work(world.engine)() as unit:
        repository = unit.communications
        repository.insert_item(
            world.principal_id,
            CommunicationMailboxItemRecord(
                item_id=item_id,
                message_id=message_id,
                mailbox_ref="mbx-synthetic",
                provider_id=provider_id,
                provider_id_format="mutable",
                first_snapshot_id=snapshots[0],
            ),
        )
        for index, snapshot_id in enumerate(snapshots):
            repository.insert_observation(
                world.principal_id,
                CommunicationObservationRecord(
                    observation_id=f"cobs_open{item_id.removeprefix('cmitm_')}x{index}",
                    item_id=item_id,
                    snapshot_id=snapshot_id,
                    record_ordinal=next(_ORDINALS),
                    classification="lane_observation_merged",
                    reasons=(),
                    folder_role=folder_role,
                    lane_verification="verified",
                    selected_field="sent",
                    selected_utc=at(17, 10),
                    received_utc=None,
                    received_state="absent",
                    sent_utc=at(17, 10),
                    sent_state="present",
                    body_sha256=hashlib.sha256(item_id.encode()).hexdigest(),
                    unique_body_sha256=None,
                    participants={},
                ),
            )


def _message(world: World, n: int, **fields: object) -> str:
    return world.message(n, subject=f"Open {n}", text="synthetic", when=at(17, 10), **fields)  # type: ignore[arg-type]


def test_one_item_answers_the_exact_quoted_link(migrated_engine: Engine) -> None:
    world = World(migrated_engine, tag="o")
    message_id = _message(world, 1, provider_id="AAMkAGI2-synthetic_one==")
    assert _read(migrated_engine, message_id) == {
        message_id: _link("AAMkAGI2%2Fsynthetic%2Bone%3D%3D")
    }


def test_the_item_with_the_newest_observation_wins(migrated_engine: Engine) -> None:
    world = World(migrated_engine, tag="n")
    # The default item (`cmitm_srchn000001`) is observed in the day-17 snapshot (NOW).
    message_id = _message(world, 1, provider_id="AAMkOLD-inbox")
    later = _snapshot(world, "nlater", LATER)
    _item(world, message_id, "cmitm_srchn000001b", "AAMkNEW-moved", [later])
    assert _read(migrated_engine, message_id)[message_id] == _link("AAMkNEW%2Fmoved")


def test_an_item_wins_by_its_latest_observation_not_its_first(migrated_engine: Engine) -> None:
    world = World(migrated_engine, tag="l")
    message_id = _message(world, 1, provider_id="AAMkMIDDLE")  # seen at NOW only
    earlier = _snapshot(world, "learlier", EARLIER)
    later = _snapshot(world, "llater", LATER)
    _item(world, message_id, "cmitm_srchl000001b", "AAMkSPANS", [earlier, later])
    assert _read(migrated_engine, message_id)[message_id] == _link("AAMkSPANS")


def test_an_equal_time_falls_to_the_lowest_item_id(migrated_engine: Engine) -> None:
    world = World(migrated_engine, tag="t")
    message_id = _message(world, 1, provider_id="AAMkHIGHER")  # item `cmitm_srcht000001`
    same = _snapshot(world, "tsame", FIRST_SEEN)
    # `cmitm_srcht0000009` < `cmitm_srcht000001` in binary order (and in en_US).
    _item(world, message_id, "cmitm_srcht0000009", "AAMkLOWER", [same])
    assert _read(migrated_engine, message_id)[message_id] == _link("AAMkLOWER")
    # Added in either order, the answer is the same.
    other = _message(world, 2, provider_id="AAMkLOWERTWO")  # item `cmitm_srcht000002`
    _item(world, other, "cmitm_srcht000002z", "AAMkHIGHERTWO", [same])
    assert _read(migrated_engine, other)[other] == _link("AAMkLOWERTWO")


def test_an_item_seen_only_through_a_retired_fixture_source_is_excluded(
    migrated_engine: Engine,
) -> None:
    world = World(migrated_engine, tag="r")
    message_id = _message(world, 1, provider_id="AAMkLIVE")
    fixture_source = _source(world, "r")
    later = _snapshot(world, "rfixture", LATER, fixture_source)
    _item(world, message_id, "cmitm_srchr000001b", "AAMkFIXTURE", [later])
    assert _read(migrated_engine, message_id)[message_id] == _link("AAMkFIXTURE")
    with migrated_engine.begin() as connection:
        connection.execute(
            smoke_fixture_retirements.insert().values(
                principal_id=P, record_id=fixture_source, plan_sha256="a" * 64
            )
        )
    assert _read(migrated_engine, message_id)[message_id] == _link("AAMkLIVE")


@pytest.mark.parametrize(
    "provider_id", ["SYNT-fixture-0001", "AAMkAG+I2/standard", "<message@example.invalid>"]
)
def test_a_non_rest_id_answers_null(migrated_engine: Engine, provider_id: str) -> None:
    world = World(migrated_engine, tag="x")
    message_id = _message(world, 1, provider_id=provider_id)
    assert _read(migrated_engine, message_id) == {message_id: None}


def test_the_newest_item_decides_even_when_its_id_is_not_rest(migrated_engine: Engine) -> None:
    """The rule picks the item first; a newest non-REST id is null, never an older link."""
    world = World(migrated_engine, tag="s")
    message_id = _message(world, 1, provider_id="AAMkOLDER")
    later = _snapshot(world, "slater", LATER)
    _item(world, message_id, "cmitm_srchs000001b", "SYNT-newer", [later])
    assert _read(migrated_engine, message_id) == {message_id: None}


def test_a_message_with_no_item_answers_null(migrated_engine: Engine) -> None:
    world = World(migrated_engine, tag="e")
    message_id = _message(world, 1, with_item=False, participants=())
    assert _read(migrated_engine, message_id) == {message_id: None}


@pytest.fixture
def statements(migrated_engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_c: Connection, _cursor: object, statement: str, *_: object) -> None:
        seen.append(statement)

    event.listen(migrated_engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(migrated_engine, "before_cursor_execute", record)


def test_the_choice_is_one_statement_per_read(
    migrated_engine: Engine, statements: list[str]
) -> None:
    world = World(migrated_engine, tag="b")
    ids = [_message(world, n, provider_id=f"AAMkBATCH{n}") for n in range(1, 8)]

    def choosing() -> list[str]:
        return [q for q in statements if "DISTINCT ON" in q and "provider_id" in q]

    statements.clear()
    one = _read(migrated_engine, ids[0])
    assert len(choosing()) == 1
    statements.clear()
    many = _read(migrated_engine, *ids)
    assert len(choosing()) == 1
    assert one[ids[0]] == many[ids[0]] == _link("AAMkBATCH1")
    assert [many[i] for i in ids] == [_link(f"AAMkBATCH{n}") for n in range(1, 8)]
    statements.clear()
    _read(migrated_engine, "cmsg_opennotthere1")
    assert choosing() == []  # nothing found: no statement
