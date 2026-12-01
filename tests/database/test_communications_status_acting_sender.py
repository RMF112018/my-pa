"""WP-SELFADDR: the owner's addresses and authorship come from the acting address.

The `database` tier, on a disposable head-migrated clone, through
`apps.cli.communications_ingest.main` as an operator runs it, over a read-only
workspace of synthetic 2.1.0 files. A message's acting address is its `sender`
participant when present, else its `from` (`self_from_sent_lane_v3`). Proved
here, for a verified and for an unverified sent lane:

* **the self set** -- a send on behalf of a colleague (`from` the colleague,
  `sender` the owner) puts the owner in the set, never the colleague; a sent
  message with no `sender` falls back to its `from`;
* **the status rule** -- the colleague's own mail to the owner waits on the
  owner (it is not the owner's); an on-behalf reply is the owner replying, in
  the same conversation and linked from another one (Q11); the on-behalf
  message itself is owner-authored;
* **the per-observation rule** (C2) -- a sent observation's acting address is
  its own `participants` evidence (`sender` when non-empty, else `from`), never
  the merged rows: an on-behalf post whose inbox copy was stored first (it
  contributed the colleague's `from` row) never makes the colleague self, and
  the colleague's own mail is not the owner's;
* **a merged list echo** (C1, R1 F1) -- the inbox echo of the owner's own list
  post (same Message-ID, the list's bounce address as `sender`), stored after
  or before the sent copy, with or without the sent copy's own `sender`: the
  bounce address never enters the self set, the post stays the owner's, and a
  colleague's post the list relays is not the owner's;
* **retirement** (C3, R2-F1) -- a retired smoke fixture's sent observation
  leaves the self set; a non-array `sender` or `from` never raises (R2-F2);
* **the recompute** -- rows stored under the v2 self rule (planted: the v2
  status of the colleague's conversation, a v2 fingerprint) are due, `restatus`
  rewrites them to the v3 statuses and `--verify` answers 0 mismatches.

Synthetic only (example.com / example.org; the fixture builder's ids are
example.invalid).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
from apps.cli import communications_ingest as cli
from sqlalchemy import Engine, text

from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from tests.database.test_communications_ingest_cli import Operator, _lock, _unlock
from tests.database.test_communications_status import (
    ALICE,
    FOLDER,
    OWNER,
    _admit,
    _by_number,
    _principal,
    _rows,
    _window,
    imid,
    rec,
)
from tests.fixtures.communications_evidence import synthetic as s

pytestmark = pytest.mark.database

COLLEAGUE: Final = "colleague@example.org"
#: Sorts before OWNER under any collation the statement could use (it orders by "C").
ALIAS: Final = "owner-alias@example.com"


def _on_behalf(record: dict[str, Any], sender: str | None) -> dict[str, Any]:
    """`record`'s `sender` participant: `sender`, or not returned (`None`)."""
    if sender is None:
        record["sender"] = {"state": "not_returned", "value": None}
    else:
        record["sender"] = s.field(s.person(sender))
    from_value = record["from"]["value"]
    record["from_sender_differ"] = sender is None or from_value["address"] != sender
    return record


def _records(verified: bool) -> list[dict[str, Any]]:
    records = [
        # 1: the owner sends on behalf of the colleague (a new conversation).
        _on_behalf(
            rec(1, folder="sent", sender=COLLEAGUE, to=(ALICE,), conv="conv-a", subject="Plan"),
            OWNER,
        ),
        # 2 and 3: Alice writes to the owner; the owner replies on the colleague's behalf.
        rec(2, conv="conv-b", when="2026-11-17T11:00:00Z"),
        _on_behalf(
            rec(
                3,
                folder="sent",
                sender=COLLEAGUE,
                to=(ALICE,),
                conv="conv-b",
                subject="RE: Budget",
                when="2026-11-17T11:30:00Z",
                in_reply_to=imid(2),
            ),
            OWNER,
        ),
        # 4: the colleague's own mail to the owner (sender = from = the colleague).
        _on_behalf(
            rec(
                4, sender=COLLEAGUE, conv="conv-c", subject="Question", when="2026-11-17T13:00:00Z"
            ),
            COLLEAGUE,
        ),
        # 5: a sent message with no `sender`: its `from` is the acting address.
        _on_behalf(
            rec(5, folder="sent", sender=ALIAS, to=(ALICE,), conv="conv-d", subject="Note"),
            None,
        ),
        # 6: mail to the alias waits on the owner (the alias is self).
        rec(6, to=(ALIAS,), conv="conv-e", subject="Alias", when="2026-11-17T14:00:00Z"),
        # 7 and 8: an on-behalf reply in another conversation, linked by In-Reply-To (Q11).
        rec(7, conv="conv-f", subject="Report", when="2026-11-17T15:00:00Z"),
        _on_behalf(
            rec(
                8,
                folder="sent",
                sender=COLLEAGUE,
                to=(ALICE,),
                conv="conv-g",
                subject="RE: Report",
                when="2026-11-17T16:00:00Z",
                in_reply_to=imid(7),
            ),
            OWNER,
        ),
    ]
    if not verified:
        for record in records:
            record["source_folder"]["folder_id"] = None
            record["source_folder"]["parent_folder_id_returned"] = None
    return records


EXPECTED: Final = {
    1: ("waiting_on_others", "inferred"),
    2: ("replied", "threaded"),
    3: ("waiting_on_others", "inferred"),
    4: ("waiting_on_me", "inferred"),
    5: ("waiting_on_others", "inferred"),
    6: ("waiting_on_me", "inferred"),
    7: ("replied", "threaded"),
    8: ("waiting_on_others", "inferred"),
}


@pytest.fixture(params=[True, False], ids=["verified", "unverified"])
def verified(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verified: bool) -> Iterator[Path]:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    publication = s.publication(_records(verified), _window(17), rich=True, version="2.1.0")
    (root / FOLDER / "20261117-comms.json").write_bytes(s.encode(publication))
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    try:
        yield root
    finally:
        _unlock(root)


def _ingested(operator: Operator) -> str:
    code, report, _ = operator("backfill", "--source", _admit(operator))
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 1), report
    return _principal(operator.engine)


def _conversations(engine: Engine) -> dict[str, str]:
    return dict(
        _rows(
            engine,
            "SELECT conversation_id, status FROM knowledge.communication_status_conversations",
        )
    )


def test_the_self_set_and_the_statuses_follow_the_acting_address(
    migrated_engine: Engine,
    workspace: Path,
    verified: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    operator = Operator(migrated_engine, capsys)
    principal = _ingested(operator)
    with ingest_unit_of_work(migrated_engine)() as unit:
        owner = unit.communications.context_self_addresses(principal, limit=20)
    assert (owner.addresses, owner.total, owner.verified) == ((ALIAS, OWNER), 2, verified)
    # The sender rows are stored: the guard is the rule, not a missing participant.
    assert _rows(
        migrated_engine,
        "SELECT count(*) FROM knowledge.communication_participants"
        " WHERE field = 'sender' AND address = 'colleague@example.org'",
    ) == [(1,)]
    assert _by_number(migrated_engine) == EXPECTED
    conversations = _conversations(migrated_engine)
    assert conversations["conv-c"] == "waiting_on_me"  # the colleague's own mail
    assert conversations["conv-b"] == "waiting_on_others"  # the owner replied on behalf
    assert conversations["conv-f"] == "replied"  # linked from conv-g (Q11)
    state = _rows(migrated_engine, "SELECT self_state FROM knowledge.communication_status_state")
    assert state == [("derived" if verified else "derived_unverified",)]


@pytest.mark.parametrize("verified", [True], ids=["verified"])
def test_restatus_recomputes_rows_stored_under_the_v2_self_rule(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """WP-SELFADDR (3): a v2 fingerprint is stale; restatus rewrites, verify answers 0."""
    operator = Operator(migrated_engine, capsys)
    _ingested(operator)
    v2 = "0" * 64  # any fingerprint but the v3 one: the stored v2 rows (deploy day)
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_messages s"
                " SET self_fingerprint = :f,"
                "  status = CASE WHEN m.identity_value = :four THEN 'waiting_on_others'"
                "   ELSE s.status END,"
                "  reasons = CASE WHEN m.identity_value = :four"
                "   THEN ARRAY['owner_authored', 'no_reply_since'] ELSE s.reasons END,"
                "  automation_sensitive = s.automation_sensitive AND m.identity_value <> :four"
                " FROM knowledge.communication_messages m"
                " WHERE m.principal_id = s.principal_id AND m.message_id = s.message_id"
            ),
            {"f": v2, "four": imid(4)},
        )
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_conversations SET self_fingerprint = :f,"
                " status = CASE WHEN conversation_id = 'conv-c' THEN 'waiting_on_others'"
                "  ELSE status END"
            ),
            {"f": v2},
        )
        connection.execute(
            text("UPDATE knowledge.communication_status_state SET self_fingerprint = :f"),
            {"f": v2},
        )
    assert _by_number(migrated_engine)[4] == ("waiting_on_others", "inferred")
    assert _conversations(migrated_engine)["conv-c"] == "waiting_on_others"
    code, dry, _ = operator("restatus", "--dry-run")
    assert (code, dry["counts"]["keys_checked"]) == (cli.EXIT_OK, 7)  # every key is due
    code, report, raw = operator("restatus")
    assert code == cli.EXIT_OK
    counts = report["counts"]
    assert (counts["self_changed"], counts["keys_checked"], counts["keys_deferred"]) == (1, 7, 0)
    assert _by_number(migrated_engine) == EXPECTED
    assert _conversations(migrated_engine)["conv-c"] == "waiting_on_me"
    code, verify, _ = operator("restatus", "--verify")
    assert (code, verify["counts"]["verify_mismatches"], verify["counts"]["keys_checked"]) == (
        cli.EXIT_OK,
        0,
        7,
    )
    assert "example" not in raw


# --- C1 (R1 F1): a merged list echo's `sender` never becomes the owner's -------------------

#: A list's bounce address: the inbox echo of the owner's own post carries it as `sender`.
BOUNCE: Final = "list-bounces@lists.example.net"
LIST: Final = "team@lists.example.net"


def _echo(when: str) -> dict[str, Any]:
    """The inbox echo of message 21: same Message-ID and body, another item, the list's `sender`."""
    record = _on_behalf(
        rec(21, sender=OWNER, to=(LIST,), conv="conv-l", subject="Agenda", when=when), BOUNCE
    )
    record["id"] = record["message_id"] = "SYNTHETIC-PROVIDER-ID-ECHO-0021"
    record["dedup_key"] = record["dedup_key"].rsplit("|", 1)[0] + "|" + record["id"]
    return record


def _sent(sent_sender: str | None, when: str) -> dict[str, Any]:
    """The owner's sent copy of message 21 (`sender` the owner, or not returned)."""
    record = rec(
        21, folder="sent", sender=OWNER, to=(LIST,), conv="conv-l", subject="Agenda", when=when
    )
    return _on_behalf(record, sent_sender)


def _relayed() -> dict[str, Any]:
    """Message 22: a colleague's own post relayed by the list to the owner."""
    return _on_behalf(
        rec(
            22,
            sender=COLLEAGUE,
            to=(OWNER,),
            cc=(LIST,),
            conv="conv-m",
            subject="Minutes",
            when="2026-11-18T10:00:00Z",
        ),
        BOUNCE,
    )


ECHO_EXPECTED: Final = {
    21: ("waiting_on_others", "inferred"),  # the owner's own post (sent copy + echo)
    22: ("waiting_on_me", "inferred"),  # the colleague's, to the owner: never owner-authored
}


@pytest.fixture(params=["sent_first", "echo_first"])
def order(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(params=[OWNER, None], ids=["sent_sender_owner", "sent_sender_absent"])
def sent_sender(request: pytest.FixtureRequest) -> str | None:
    return request.param  # type: ignore[no-any-return]


@pytest.fixture
def echo_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, sent_sender: str | None
) -> Iterator[Path]:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    sent, echo = _sent(sent_sender, "2026-11-17T12:00:00Z"), _echo("2026-11-18T09:00:00Z")
    if order == "echo_first":
        sent, echo = _sent(sent_sender, "2026-11-18T09:00:00Z"), _echo("2026-11-17T12:00:00Z")
    first, second = (sent, echo) if order == "sent_first" else (echo, sent)
    days = {17: [first], 18: [second, _relayed()]}
    for day, records in days.items():
        publication = s.publication(records, _window(day), rich=True, version="2.1.0")
        (root / FOLDER / f"202611{day}-comms.json").write_bytes(s.encode(publication))
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    try:
        yield root
    finally:
        _unlock(root)


def test_a_merged_list_echo_never_puts_its_sender_in_the_self_set(
    migrated_engine: Engine,
    echo_workspace: Path,
    order: str,
    sent_sender: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R1 F1: the self set reads only rows a sent observation contributed, in either order."""
    operator = Operator(migrated_engine, capsys)
    code, report, _ = operator("backfill", "--source", _admit(operator))
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 2), report
    principal = _principal(migrated_engine)
    # One message, two items: the echo merged into the sent copy's message, and the
    # bounce address is stored as its `sender` (the guard is the rule, not a missing row).
    assert _rows(
        migrated_engine,
        "SELECT count(DISTINCT i.item_id), count(DISTINCT p.address) FILTER"
        " (WHERE p.field = 'sender' AND p.address = 'list-bounces@lists.example.net')"
        " FROM knowledge.communication_messages m"
        " JOIN knowledge.communication_mailbox_items i USING (principal_id, message_id)"
        " JOIN knowledge.communication_participants p USING (principal_id, message_id)"
        " WHERE m.identity_value = '<synthetic-0021@example.invalid>'",
    ) == [(2, 1)]
    with ingest_unit_of_work(migrated_engine)() as unit:
        owner = unit.communications.context_self_addresses(principal, limit=20)
    assert (owner.addresses, owner.total, owner.verified) == ((OWNER,), 1, True)
    assert _by_number(migrated_engine) == ECHO_EXPECTED
    assert _conversations(migrated_engine) == {
        "conv-l": "waiting_on_others",
        "conv-m": "waiting_on_me",
    }


# --- C2: the prod pattern -- an on-behalf post whose inbox copy was stored first -------------


def _on_behalf_copy(folder: str, when: str) -> dict[str, Any]:
    """Message 31, sent by the owner on behalf of the colleague: its sent or its inbox copy."""
    record = _on_behalf(
        rec(
            31,
            folder=folder,
            sender=COLLEAGUE,
            to=(ALICE,),
            conv="conv-p",
            subject="Plan",
            when=when,
        ),
        OWNER,
    )
    if folder == "inbox":
        record["id"] = record["message_id"] = "SYNTHETIC-PROVIDER-ID-INBOX-0031"
        record["dedup_key"] = record["dedup_key"].rsplit("|", 1)[0] + "|" + record["id"]
    return record


def _colleagues_own() -> dict[str, Any]:
    """Message 32: the colleague's own mail to the owner (`sender` = `from` = the colleague)."""
    return _on_behalf(
        rec(32, sender=COLLEAGUE, conv="conv-q", subject="Question", when="2026-11-18T10:00:00Z"),
        COLLEAGUE,
    )


@pytest.fixture
def on_behalf_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> Iterator[Path]:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    first, second = ("sent", "inbox") if order == "sent_first" else ("inbox", "sent")
    days = {
        17: [_on_behalf_copy(first, "2026-11-17T12:00:00Z")],
        18: [_on_behalf_copy(second, "2026-11-18T09:00:00Z"), _colleagues_own()],
    }
    for day, records in days.items():
        publication = s.publication(records, _window(day), rich=True, version="2.1.0")
        (root / FOLDER / f"202611{day}-comms.json").write_bytes(s.encode(publication))
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    try:
        yield root
    finally:
        _unlock(root)


@pytest.mark.parametrize("order", ["sent_first", "inbox_first"])
def test_an_on_behalf_post_stored_inbox_copy_first_never_makes_the_colleague_self(
    migrated_engine: Engine,
    on_behalf_workspace: Path,
    order: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """C2 (the live prod case): each sent observation's own participants, never the rows.

    The inbox copy stored first contributes the merged `from` (the colleague) and
    `sender` (the owner) rows, so the sent copy contributes none; the verified
    sent observation's own `sender` is still the owner, and only the owner.
    """
    operator = Operator(migrated_engine, capsys)
    code, report, _ = operator("backfill", "--source", _admit(operator))
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 2), report
    principal = _principal(migrated_engine)
    # One message, two items; the first-stored copy contributed every row of message 31
    # (the colleague's `from` and the owner's `sender`).
    assert _rows(
        migrated_engine,
        "SELECT count(DISTINCT i.item_id), array_agg(DISTINCT o.folder_role),"
        " array_agg(DISTINCT p.field || ':' || p.address ORDER BY p.field || ':' || p.address)"
        " FROM knowledge.communication_messages m"
        " JOIN knowledge.communication_mailbox_items i USING (principal_id, message_id)"
        " JOIN knowledge.communication_participants p USING (principal_id, message_id)"
        " JOIN knowledge.communication_observations o"
        "  ON o.principal_id = p.principal_id AND o.observation_id = p.first_observation_id"
        " WHERE m.identity_value = '<synthetic-0031@example.invalid>'"
        "  AND p.field IN ('from', 'sender')",
    ) == [
        (
            2,
            ["sent" if order == "sent_first" else "inbox"],
            [f"from:{COLLEAGUE}", f"sender:{OWNER}"],
        )
    ]
    with ingest_unit_of_work(migrated_engine)() as unit:
        owner = unit.communications.context_self_addresses(principal, limit=20)
    assert (owner.addresses, owner.total, owner.verified) == ((OWNER,), 1, True)
    assert _by_number(migrated_engine) == {
        31: ("waiting_on_others", "inferred"),  # the owner's, sent on behalf
        32: ("waiting_on_me", "inferred"),  # the colleague's own: never owner-authored
    }
    assert _conversations(migrated_engine) == {
        "conv-p": "waiting_on_others",
        "conv-q": "waiting_on_me",
    }


# --- C3 (R2-F1): a retired smoke fixture's sent observation leaves the self set -------------

FIXTURE_SENDER: Final = "smoke-fixture@example.org"


@pytest.fixture
def fixture_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    records = [
        # 41: the owner's own sent mail; 42: a smoke fixture's sent mail from a fixture address.
        _on_behalf(rec(41, folder="sent", sender=OWNER, to=(ALICE,), conv="conv-r"), OWNER),
        _on_behalf(rec(42, folder="sent", sender=FIXTURE_SENDER, to=(ALICE,), conv="conv-s"), None),
    ]
    publication = s.publication(records, _window(17), rich=True, version="2.1.0")
    (root / FOLDER / "20261117-comms.json").write_bytes(s.encode(publication))
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    try:
        yield root
    finally:
        _unlock(root)


def test_a_retired_fixtures_sent_observation_leaves_the_self_set(
    migrated_engine: Engine, fixture_workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R2-F1: the self set honours the smoke-fixture retirement marker, as the base did.

    Observations carry no fixture key, so the statement reaches the marker
    through the message's mailbox item; the evidence itself is not removed.
    """
    from my_pa.infrastructure.persistence.tables import smoke_fixture_retirements

    operator = Operator(migrated_engine, capsys)
    principal = _ingested(operator)

    def self_set() -> tuple[tuple[str, ...], int, bool]:
        with ingest_unit_of_work(migrated_engine)() as unit:
            found = unit.communications.context_self_addresses(principal, limit=20)
        return found.addresses, found.total, found.verified

    assert self_set() == ((OWNER, FIXTURE_SENDER), 2, True)
    [(retired,)] = _rows(
        migrated_engine,
        "SELECT message_id FROM knowledge.communication_messages"
        " WHERE identity_value = '<synthetic-0042@example.invalid>'",
    )
    with migrated_engine.begin() as connection:
        connection.execute(
            smoke_fixture_retirements.insert().values(
                principal_id=principal, record_id=retired, plan_sha256="a" * 64
            )
        )
    assert self_set() == ((OWNER,), 1, True)
    # The retired fixture's sent observation is still stored.
    assert _rows(
        migrated_engine,
        "SELECT count(*) FROM knowledge.communication_observations o"
        " JOIN knowledge.communication_mailbox_items i USING (principal_id, item_id)"
        " JOIN knowledge.communication_messages m USING (principal_id, message_id)"
        " WHERE m.identity_value = '<synthetic-0042@example.invalid>'"
        "  AND o.folder_role = 'sent'",
    ) == [(1,)]


def test_a_non_array_sender_or_from_never_raises(migrated_engine: Engine) -> None:
    """R2-F2: a non-array `sender` counts as absent; a non-array `from` yields no address."""
    from typing import cast

    from sqlalchemy import Integer, Table, column, func, select, values
    from sqlalchemy.dialects.postgresql import JSONB

    from my_pa.infrastructure.persistence.communications import _acting_json

    cases = [
        (1, {"sender": "owner@example.com", "from": ["alias@example.com"]}),
        (2, {"sender": None, "from": ["alias@example.com"]}),
        (3, {"sender": [], "from": "alias@example.com"}),
        (4, {"from": {"address": "alias@example.com"}}),
        (5, {"sender": ["owner@example.com"], "from": ["alias@example.com"]}),
    ]
    observations = values(
        column("n", Integer), column("participants", JSONB), name="observations"
    ).data(cases)
    acting = func.jsonb_array_elements_text(_acting_json(cast(Table, observations)))
    with migrated_engine.connect() as connection:
        found = connection.execute(
            select(observations.c.n, acting.label("address")).order_by(observations.c.n)
        ).all()
    assert [tuple(row) for row in found] == [
        (1, "alias@example.com"),
        (2, "alias@example.com"),
        (5, "owner@example.com"),
    ]
