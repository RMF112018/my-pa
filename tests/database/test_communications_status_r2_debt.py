"""The WP-MS2 R2 test debt on PostgreSQL, paid in WP-MS3 (the R2 surviving SQL mutants).

Each test names the mutant it kills:

* `sql_linking_no_refs` -- a Q11 link through `References` only (no
  `In-Reply-To`): the owner's reply in another conversation still decides the
  inbound message (`list_messages_linking_to` matches `reference_ids`);
* `sql_view_no_latest` -- the status views carry a conversation's latest
  member even when it is neither on the page nor waiting, so the displayed
  conversation status is the latest member's;
* `sql_summary_no_fp` -- a row whose self fingerprint is not the state row's
  counts as stale in `status_summary`.

Synthetic only (example.com / example.org; the fixture builder's ids are
example.invalid).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from apps.cli import communications_ingest as cli
from sqlalchemy import Engine, text

from my_pa.application.communications_search import CommunicationsReads, ReadRequest
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.domain.communications.mail_status import RULE_VERSION
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from tests.database.test_communications_ingest_cli import Operator, _lock, _unlock
from tests.database.test_communications_status import (
    ALICE,
    FOLDER,
    OWNER,
    _admit,
    _principal,
    _window,
    imid,
    rec,
)
from tests.fixtures.communications_evidence import synthetic as s

pytestmark = pytest.mark.database

DAY: Final = [
    rec(1, conv="conv-1", when="2026-11-17T09:00:00Z"),
    # The owner's reply in another conversation, naming message 1 by References only.
    rec(
        2,
        folder="sent",
        sender=OWNER,
        to=(ALICE,),
        conv="conv-2",
        subject="RE: Budget",
        when="2026-11-17T10:00:00Z",
        references=[imid(1)],
    ),
    # conv-3: an inbound replied by the owner (the latest member, waiting on others).
    rec(3, conv="conv-3", when="2026-11-17T11:00:00Z"),
    rec(
        4,
        folder="sent",
        sender=OWNER,
        to=(ALICE,),
        conv="conv-3",
        subject="RE: Budget",
        when="2026-11-17T12:00:00Z",
        in_reply_to=imid(3),
    ),
]


@pytest.fixture
def operator(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Operator]:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    (root / FOLDER / "20261117-comms.json").write_bytes(
        s.encode(s.publication(DAY, _window(17), rich=True, version="2.1.0"))
    )
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    built = Operator(migrated_engine, capsys)
    try:
        code, report, _ = built("backfill", "--source", _admit(built))
        assert code == cli.EXIT_OK, report
        assert built("restatus")[0] == cli.EXIT_OK
        yield built
    finally:
        _unlock(root)


def _status(engine: Engine, n: int) -> tuple[str, str, list[str]]:
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT s.status, s.basis, s.reasons FROM knowledge.communication_status_messages s"
                " JOIN knowledge.communication_messages m USING (principal_id, message_id)"
                " WHERE m.identity_value = :i"
            ),
            {"i": imid(n)},
        ).one()
    return row[0], row[1], list(row[2])


def _id(engine: Engine, n: int) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text(
                    "SELECT message_id FROM knowledge.communication_messages"
                    " WHERE identity_value = :i"
                ),
                {"i": imid(n)},
            ).scalar_one()
        )


def test_sql_linking_no_refs_a_references_only_cross_conversation_link(operator: Operator) -> None:
    engine = operator.engine
    assert _status(engine, 1) == ("replied", "threaded", ["threaded_references"])
    with engine.connect() as connection:
        linking = SqlCommunicationsRepository(connection).list_messages_linking_to(
            _principal(engine), [imid(1).strip("<>")]
        )
    assert linking == (_id(engine, 2),)


def test_sql_view_no_latest_the_latest_member_is_always_viewed(operator: Operator) -> None:
    engine = operator.engine
    principal = _principal(engine)
    assert _status(engine, 3)[0] == "replied"
    assert _status(engine, 4)[0] == "waiting_on_others"
    with engine.connect() as connection:
        views = SqlCommunicationsRepository(connection).list_status_views(
            principal, [_id(engine, 3)]
        )
    assert {v.status.message_id for v in views} == {_id(engine, 3), _id(engine, 4)}
    reads = CommunicationsReads(unit_of_work=ingest_unit_of_work(engine))
    (message,) = reads.read(principal, ReadRequest(message_ids=(_id(engine, 3),))).messages
    assert message.status is not None and message.status.conversation is not None
    assert message.status.conversation.status == "waiting_on_others"
    assert message.status.message is not None and message.status.message.status == "replied"


def test_sql_summary_no_fp_a_foreign_fingerprint_is_stale(operator: Operator) -> None:
    engine = operator.engine
    principal = _principal(engine)
    with engine.connect() as connection:
        summary = SqlCommunicationsRepository(connection).status_summary(
            principal, rule_version=RULE_VERSION
        )
    assert summary.stale == 0
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_messages SET self_fingerprint = :f"
                " WHERE message_id = :m"
            ),
            {"f": "0" * 64, "m": _id(engine, 1)},
        )
    with engine.connect() as connection:
        summary = SqlCommunicationsRepository(connection).status_summary(
            principal, rule_version=RULE_VERSION
        )
    assert summary.stale == 1
