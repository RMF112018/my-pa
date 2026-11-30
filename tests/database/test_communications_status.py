"""WP-MS2: the mail status projection end to end on PostgreSQL (D0 sections 3-5 and 9).

The `database` tier, on a disposable head-migrated clone, through
`apps.cli.communications_ingest.main` as an operator runs it, over a read-only
workspace directory of synthetic 2.1.0 files. Proved here:

* **ingest plus recompute** -- each status of the synthetic paths after the
  backfill, the Q11 cross-conversation reply, the state row;
* **restatus and `--verify`** -- the dry run writes nothing; `--limit`
  defers and a second run resumes and records the full pass; a rerun writes
  nothing; `--verify` answers 0 mismatches, and finds a planted one (exit 3);
  `lock_held` while another session holds `COMMS_INGEST_LOCK_KEY`;
* **the text rederive recomputes** -- a forward note whose stored text is
  re-derived moves its message's status in the same transaction;
* **SQL stage B against `finalize_conversation`** (the STOP condition): for
  every status value and two automated-sender lists, the statement's filter
  keeps exactly the messages the Python reference does;
* **filter and cursor exactness for every limit**;
* **the statement count** -- a computed search or read runs exactly 2
  statements that name a status table, and the filter adds none;
* **fake parity and order independence** -- the in-memory world and
  PostgreSQL give the same projection, and so does another ingest order.

Synthetic only (example.com / example.org; the fixture builder's ids are
example.invalid).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

import pytest
from apps.cli import communications_ingest as cli
from sqlalchemy import Engine, event, text
from sqlalchemy.engine import Connection

from my_pa.application.communications_search import (
    CommunicationsReads,
    ReadRequest,
    SearchRequest,
)
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.contracts.ports import CommunicationSearchQuery
from my_pa.domain.communications.mail_status import (
    MailStatus,
    MessageStatus,
    StatusBasis,
    finalize_conversation,
)
from my_pa.domain.communications.search_text import SEARCH_TEXT_VERSION_V1
from my_pa.infrastructure.jobs.cycle_scheduler import COMMS_INGEST_LOCK_KEY
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from tests.database.test_communications_ingest_cli import Operator, _lock, _unlock
from tests.fixtures.communications_evidence import synthetic as s
from tests.unit.communications_ingest_fakes import unit_of_work_factory
from tests.unit.test_communications_ingest import P as FAKE_P
from tests.unit.test_communications_ingest import Scene

pytestmark = pytest.mark.database

FOLDER: Final = "My PA/Daily Intelligence/communications"
OWNER: Final = "owner@example.com"
ALICE: Final = "alice@example.org"
BOT: Final = "noreply@example.org"
STATUS_TABLES: Final = (
    "communication_status_messages",
    "communication_status_conversations",
    "communication_status_state",
)


def imid(n: int) -> str:
    return f"<synthetic-{n:04d}@example.invalid>"


def rec(
    n: int,
    *,
    folder: str = "inbox",
    sender: str = ALICE,
    to: tuple[str, ...] = (OWNER,),
    cc: tuple[str, ...] = (),
    subject: str = "Budget",
    conv: str | None = None,
    when: str = "2026-11-17T12:00:00Z",
    content: str = "<p>Synthetic body.</p>",
    **signals: object,
) -> dict[str, Any]:
    record = s.message(n, folder=folder, selected=when, sender=sender, subject=subject)
    record["conversation_id"] = conv if conv is not None else f"conv-{n}"
    record["to"] = s.field([s.person(a) for a in to])
    record["cc"] = s.field([s.person(a) for a in cc])
    record = s.richen(record)
    record["body"] = s.body(content)
    record["unique_body"].update(
        content=content, sha256=record["body"]["sha256"], utf8_bytes=record["body"]["utf8_bytes"]
    )
    if signals:
        defaults: dict[str, object] = {"verb": None, "verb_name": None, "verb_time": None}
        record = s.with_signals(record, **{**defaults, **signals})
    return record


def _window(day: int) -> dict[str, Any]:
    return s.window(
        f"2026-11-{day:02d}T05:00:00Z", f"2026-11-{day + 1:02d}T04:59:59Z", 24, "weekday_prior_24h"
    )


def _no_conversation(record: dict[str, Any]) -> dict[str, Any]:
    record["conversation_id"] = None
    record["conversation_id_state"] = "not_returned"
    return record


DAY_17: Final = [
    rec(1, conv="conv-1", verb=104, verb_name="forward", verb_time="2026-11-17T13:00:00Z"),
    rec(
        2,
        folder="sent",
        sender=OWNER,
        to=("carol@example.org",),
        conv="conv-1",
        subject="FW: Budget",
        when="2026-11-17T13:00:30Z",
        content="<p>FYI, see below.</p>",
        in_reply_to=imid(1),
    ),
    rec(3, sender=BOT),
    rec(4, to=("carol@example.org",), cc=(OWNER,)),
    rec(5, flag_status="flagged"),
    rec(6, folder="sent", sender=OWNER, to=(ALICE,), subject="Question"),
    rec(7, to=("all-staff@example.org",)),
    _no_conversation(rec(8)),
]
DAY_18: Final = [
    rec(9, when="2026-11-18T09:00:00Z"),
    rec(
        10,
        folder="sent",
        sender=OWNER,
        to=(ALICE,),
        subject="RE: Budget",
        when="2026-11-18T09:30:00Z",
        in_reply_to=imid(9),
    ),
    rec(11, conv="conv-6", subject="RE: Question", when="2026-11-18T10:00:00Z"),
]
FILES: Final = {
    "20261117-comms.json": s.encode(s.publication(DAY_17, _window(17), rich=True, version="2.1.0")),
    "20261118-comms.json": s.encode(s.publication(DAY_18, _window(18), rich=True, version="2.1.0")),
}
EXPECTED: Final = {
    1: ("forwarded_for_reference", "outlook"),
    2: ("forwarded_for_reference", "inferred"),
    3: ("waiting_on_me", "inferred"),
    4: ("no_action_needed", "inferred"),
    5: ("waiting_on_me", "outlook"),
    6: ("no_action_needed", "inferred"),
    7: ("unknown", "inferred"),
    8: ("waiting_on_me", "inferred"),
    9: ("replied", "threaded"),
    10: ("waiting_on_others", "inferred"),
    11: ("waiting_on_me", "inferred"),
}


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    for name, data in FILES.items():
        (root / FOLDER / name).write_bytes(data)
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    try:
        yield root
    finally:
        _unlock(root)


def _admit(operator: Operator) -> str:
    code, out, _ = operator(
        "admit",
        "--consumer",
        "communications_evidence_v2",
        "--workspace",
        "mcp",
        "--path-prefix",
        FOLDER + "/",
        "--file-pattern",
        "*-comms.json",
    )
    assert code == cli.EXIT_OK, out
    return str(out["ingest_source_id"])


def _ingested(operator: Operator) -> str:
    code, report, _ = operator("backfill", "--source", _admit(operator))
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 2), report
    return _principal(operator.engine)


def _principal(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text("SELECT DISTINCT principal_id FROM knowledge.ingest_snapshots")
            ).scalar_one()
        )


def _rows(engine: Engine, sql: str) -> list[tuple[Any, ...]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(sql))]


def _by_number(engine: Engine) -> dict[int, tuple[str, str]]:
    found = _rows(
        engine,
        "SELECT m.identity_value, s.status, s.basis FROM knowledge.communication_status_messages s"
        " JOIN knowledge.communication_messages m USING (principal_id, message_id)",
    )
    return {int(value[11:15]): (status, basis) for value, status, basis in found}


def _projection(engine: Engine) -> list[tuple[Any, ...]]:
    return sorted(
        _rows(
            engine,
            "SELECT m.identity_value, s.status, s.basis, s.reasons, s.automation_sensitive,"
            " s.outlook_last_verb, s.outlook_flag_status,"
            " ARRAY(SELECT e.identity_value FROM knowledge.communication_messages e"
            "  WHERE e.principal_id = s.principal_id AND e.message_id = ANY(s.evidence_message_ids)"
            "  ORDER BY e.identity_value)"
            " FROM knowledge.communication_status_messages s"
            " JOIN knowledge.communication_messages m USING (principal_id, message_id)",
        ),
        key=repr,
    )


def _status_counts(operator: Operator) -> dict[str, int]:
    return {
        table: operator.scalar(f"SELECT count(*) FROM knowledge.{table}")  # noqa: S608
        for table in STATUS_TABLES
    }


# ---- ingest plus recompute -------------------------------------------------------------


def test_the_ingest_computes_every_path_in_its_transaction(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    _ingested(operator)
    assert _by_number(migrated_engine) == EXPECTED
    state = _rows(
        migrated_engine,
        "SELECT rule_version, self_state, full_pass_rule_version"
        " FROM knowledge.communication_status_state",
    )
    assert state == [("mail_status_v1", "derived", None)]
    conversations = dict(
        _rows(
            migrated_engine,
            "SELECT conversation_id, status FROM knowledge.communication_status_conversations",
        )
    )
    assert conversations["conv-6"] == "waiting_on_me"  # the later inbound reply waits
    assert conversations["conv-1"] == "forwarded_for_reference"
    assert "SYNTHETIC-CONVERSATION-0008" not in conversations  # no conversation, no row


# ---- restatus and verify ----------------------------------------------------------------


def test_restatus_dry_run_resume_full_pass_verify_and_lock(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    _ingested(operator)
    # A rule-version change is simulated by staling every row's fingerprint.
    with migrated_engine.begin() as connection:
        connection.execute(
            text("UPDATE knowledge.communication_status_messages SET self_fingerprint = :f"),
            {"f": "0" * 64},
        )
    before = _status_counts(operator)
    code, dry, raw = operator("restatus", "--dry-run")
    assert (code, dry["dry_run"], dry["counts"]["keys_checked"]) == (cli.EXIT_OK, True, 9)
    assert _status_counts(operator) == before
    with migrated_engine.connect() as holder:
        assert holder.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": COMMS_INGEST_LOCK_KEY}
        ).scalar_one()
        holder.commit()
        try:
            assert operator("restatus")[:2] == (
                cli.EXIT_REFUSED,
                {"command": "restatus", "refused": "lock_held"},
            )
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": COMMS_INGEST_LOCK_KEY})
            holder.commit()
    code, first, _ = operator("restatus", "--limit", "4")
    assert code == cli.EXIT_OK
    assert (first["counts"]["keys_checked"], first["counts"]["keys_deferred"]) == (4, 5)
    assert first["counts"]["full_pass_recorded"] == 0
    code, second, _ = operator("restatus")
    assert (code, second["counts"]["keys_checked"], second["counts"]["full_pass_recorded"]) == (
        cli.EXIT_OK,
        5,
        1,
    )
    assert _by_number(migrated_engine) == EXPECTED
    projection = _projection(migrated_engine)
    code, again, _ = operator("restatus")
    assert (again["counts"]["keys_checked"], again["counts"]["messages_written"]) == (0, 0)
    assert _projection(migrated_engine) == projection
    code, verify, raw_verify = operator("restatus", "--verify")
    assert (code, verify["counts"]["verify_mismatches"], verify["counts"]["keys_checked"]) == (
        cli.EXIT_OK,
        0,
        9,
    )
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_status_messages SET status = 'unknown',"
                " automation_sensitive = false WHERE status = 'replied'"
            )
        )
    code, planted, _ = operator("restatus", "--verify")
    assert (code, planted["counts"]["verify_mismatches"]) == (cli.EXIT_RUN_INCOMPLETE, 1)
    for output in (raw, raw_verify):
        assert "example" not in output and "Budget" not in output


def test_the_text_rederive_recomputes_the_forward(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    _ingested(operator)
    assert _by_number(migrated_engine)[1][0] == "forwarded_for_reference"
    # The stored text of the forward is an older derivation saying otherwise.
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.communication_messages SET search_text = 'Please handle.',"
                " search_text_sha256 = :d, search_text_version = :v WHERE identity_value = :i"
            ),
            {"d": "1" * 64, "v": SEARCH_TEXT_VERSION_V1, "i": imid(2)},
        )
        connection.execute(
            text("UPDATE knowledge.communication_status_messages SET self_fingerprint = :f"),
            {"f": "0" * 64},
        )
    code, _, _ = operator("restatus", "--verify")
    assert code == cli.EXIT_RUN_INCOMPLETE  # the stored inputs moved
    assert operator("restatus")[0] == cli.EXIT_OK
    assert _by_number(migrated_engine)[1][0] == "forwarded_for_action"
    code, report, _ = operator("rederive")
    assert (code, report["counts"]["messages_text_changed"]) == (cli.EXIT_OK, 1)
    assert _by_number(migrated_engine)[1][0] == "forwarded_for_reference"
    assert operator("restatus", "--verify")[1]["counts"]["verify_mismatches"] == 0


# ---- SQL stage B against the Python reference --------------------------------------------


def _python_final(engine: Engine, principal_id: str, automated: frozenset[str]) -> dict[str, str]:
    rows = _rows(
        engine,
        "SELECT s.message_id, s.conversation_id, s.status, s.basis, s.reasons,"
        " s.evidence_message_ids, s.automation_sensitive, m.message_time, m.sender_address"
        " FROM knowledge.communication_status_messages s"
        " JOIN knowledge.communication_messages m USING (principal_id, message_id)",
    )
    groups: dict[str, list[tuple[MessageStatus, Any, str | None]]] = {}
    lone: dict[str, tuple[MessageStatus, Any, str | None]] = {}
    for message_id, conversation, status, basis, reasons, evidence, sensitive, at, sender in rows:
        stored = MessageStatus(
            message_id,
            conversation,
            MailStatus(status),
            StatusBasis(basis),
            tuple(reasons),
            tuple(evidence),
            sensitive,
        )
        if conversation is None:
            lone[message_id] = (stored, at, sender)
        else:
            groups.setdefault(conversation, []).append((stored, at, sender))
    final: dict[str, str] = {}
    for members in groups.values():
        whole = finalize_conversation(members, automated=automated)
        for stored, _, _ in members:
            final[stored.message_id] = whole.status.value
    for message_id, member in lone.items():
        final[message_id] = finalize_conversation([member], automated=automated).status.value
    return final


def _sql_filtered(
    engine: Engine, principal_id: str, statuses: tuple[str, ...], automated: tuple[str, ...]
) -> set[str]:
    with engine.connect() as connection:
        rows = SqlCommunicationsRepository(connection).search_messages(
            principal_id,
            CommunicationSearchQuery(
                query=None,
                english_terms=False,
                text_fallback=False,
                phrases=(),
                excluded=None,
                identifiers=(),
                identifier_version="comms_identifiers_v2",
                participants=(),
                participants_all=False,
                from_utc=None,
                to_utc=None,
                folder_role=None,
                conversation_id=None,
                collapse=False,
                after=None,
                limit=1000,
                statuses=statuses,
                automated_senders=automated,
            ),
        )
    return {row.message_id for row in rows}


@pytest.mark.parametrize("automated", [(), (BOT,), (BOT, ALICE)])
def test_sql_stage_b_equals_python_finalize_for_every_status(
    migrated_engine: Engine,
    workspace: Path,
    capsys: pytest.CaptureFixture[str],
    automated: tuple[str, ...],
) -> None:
    principal = _ingested(Operator(migrated_engine, capsys))
    final = _python_final(migrated_engine, principal, frozenset(automated))
    assert len(final) == 11
    disagreements = {}
    for status in MailStatus:
        expected = {m for m, value in final.items() if value == status.value}
        got = _sql_filtered(migrated_engine, principal, (status.value,), automated)
        if got != expected:
            disagreements[status.value] = (sorted(got - expected), sorted(expected - got))
    assert not disagreements, disagreements
    union = _sql_filtered(migrated_engine, principal, tuple(s.value for s in MailStatus), automated)
    assert union == set(final)
    with migrated_engine.connect() as connection:
        bot = connection.execute(
            text(
                "SELECT message_id FROM knowledge.communication_messages WHERE identity_value = :i"
            ),
            {"i": imid(3)},
        ).scalar_one()
    assert final[bot] == ("no_action_needed" if BOT in automated else "waiting_on_me")


# ---- filter and cursor exactness ---------------------------------------------------------


@pytest.mark.parametrize("collapse", ["conversation", "none"])
def test_the_status_filter_pages_exactly_for_every_limit(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str], collapse: str
) -> None:
    operator = Operator(migrated_engine, capsys)
    principal = _ingested(operator)
    assert operator("restatus")[0] == cli.EXIT_OK
    reads = CommunicationsReads(unit_of_work=ingest_unit_of_work(migrated_engine))
    statuses = ("waiting_on_me", "no_action_needed", "replied")
    whole = reads.search(principal, SearchRequest(status=statuses, collapse=collapse, limit=50))
    expected = [r.message_id for r in whole.results]
    assert whole.next_cursor is None and len(expected) >= 4
    for limit in range(1, len(expected) + 1):
        seen: list[str] = []
        cursor = None
        while True:
            page = reads.search(
                principal,
                SearchRequest(status=statuses, collapse=collapse, limit=limit, cursor=cursor),
            )
            seen.extend(r.message_id for r in page.results)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert seen == expected, limit


# ---- the statement count -----------------------------------------------------------------


@contextmanager
def _statements(engine: Engine) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_c: Connection, _cursor: object, statement: str, *_: object) -> None:
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


def test_a_computed_read_costs_at_most_two_more_statements(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    principal = _ingested(operator)
    assert operator("restatus")[0] == cli.EXIT_OK
    reads = CommunicationsReads(
        unit_of_work=ingest_unit_of_work(migrated_engine), automated_senders=(BOT,)
    )

    def status_statements(seen: list[str]) -> list[str]:
        return [q for q in seen if "communication_status_" in q]

    with _statements(migrated_engine) as plain:
        answer = reads.search(principal, SearchRequest(limit=20))
    assert answer.status_state.state == "ready"
    with _statements(migrated_engine) as filtered:
        reads.search(principal, SearchRequest(limit=20, status=("waiting_on_me",)))
    assert len(status_statements(plain)) == 2
    assert len(filtered) == len(plain)  # the filter is inside the search statement
    assert len(status_statements(filtered)) == 3  # the 2, plus the search statement itself
    ids = [r.message_id for r in answer.results][:25]
    with _statements(migrated_engine) as read:
        reads.read(principal, ReadRequest(message_ids=tuple(ids)))
    assert len(status_statements(read)) == 2


# ---- fake parity and order independence --------------------------------------------------


def _fake_projection(scene: Scene) -> list[tuple[Any, ...]]:
    by_id = {m.message_id: m.identity_value for m in scene.world.messages.values()}
    return sorted(
        (
            (
                by_id[r.message_id],
                r.status,
                r.basis,
                list(r.reasons),
                r.automation_sensitive,
                r.outlook_last_verb,
                r.outlook_flag_status,
                sorted(by_id[e] for e in r.evidence_message_ids),
            )
            for r in scene.world.statuses.values()
        ),
        key=repr,
    )


def test_the_fake_and_postgresql_agree_in_any_ingest_order(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    _ingested(operator)
    assert operator("restatus")[0] == cli.EXIT_OK
    sql = [
        tuple(list(v) if isinstance(v, list) else v for v in row)
        for row in _projection(migrated_engine)
    ]
    for order in itertools.permutations(FILES.items()):
        scene = Scene()
        for name, data in order:
            assert scene.ingest(name, data).counts["snapshots_ingested"] == 1
        CommunicationsRestatus(unit_of_work=unit_of_work_factory(scene.world)).restatus(FAKE_P)
        assert _fake_projection(scene) == sql


# ---- WP-MS2 C1 F1: above the PostgreSQL bind-parameter limit -------------------------------

#: More status rows than one multi-row statement could bind (18 columns x 3,641 > 65,535).
LARGE: Final = 4_000
#: More conversation rows than one statement could bind (12 columns x 5,462 > 65,535).
LARGE_CONVERSATIONS: Final = 5_500
#: The owner's one Sent message: the self set is derived from it.
OWNER_SENT: Final = (("waiting_on_others", "inferred"), 1)


def _owner_sent() -> dict[str, Any]:
    return rec(9999, folder="sent", sender=OWNER, to=(ALICE,), subject="Hello")


def _files_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]
) -> Path:
    root = tmp_path / "workspace"
    (root / FOLDER).mkdir(parents=True)
    for name, data in files.items():
        (root / FOLDER / name).write_bytes(data)
    _lock(root)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACES", f"mcp={root};mode=direct")
    monkeypatch.delenv("MY_PA_FILES_WORKSPACE_ROOT", raising=False)
    return root


@contextmanager
def _large_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> Iterator[None]:
    data = s.encode(
        s.publication([*records, _owner_sent()], _window(17), rich=True, version="2.1.0")
    )
    root = _files_workspace(tmp_path, monkeypatch, {"20261117-comms.json": data})
    try:
        yield
    finally:
        _unlock(root)


def _large_snapshot(operator: Operator, *, recompute: bool, signals: bool) -> dict[str, Any]:
    from my_pa.application import communications_ingest as ingest_module

    with pytest.MonkeyPatch.context() as patch:
        if not recompute:
            patch.setattr(ingest_module, "recompute_touched", lambda *_a, **_k: None)
        if not signals:
            patch.setattr(ingest_module._Apply, "write_signals", lambda self: None)
        code, report, _ = operator("backfill", "--source", _admit(operator))
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 1), report["counts"]
    return report


def _status_by_basis(operator: Operator) -> dict[tuple[str, str], int]:
    return {
        (str(status), str(basis)): int(n)
        for status, basis, n in _rows(
            operator.engine,
            "SELECT status, basis, count(*) FROM knowledge.communication_status_messages"
            " GROUP BY status, basis",
        )
    }


def test_a_snapshot_above_the_bind_limit_ingests_and_recomputes(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One snapshot of 5,500 conversations: the recompute writes them all in its transaction."""
    records = [rec(n, flag_status="flagged") for n in range(1, LARGE_CONVERSATIONS + 1)]
    with _large_workspace(tmp_path, monkeypatch, records):
        operator = Operator(migrated_engine, capsys)
        _large_snapshot(operator, recompute=True, signals=True)
        assert _status_by_basis(operator) == dict(
            [(("waiting_on_me", "outlook"), LARGE_CONVERSATIONS), OWNER_SENT]
        )
        assert (
            _status_counts(operator)["communication_status_conversations"]
            == LARGE_CONVERSATIONS + 1
        )


def test_the_signals_rederive_of_a_large_snapshot_recomputes_it(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`rederive --signals` over LARGE messages: their status moves to the flag, in one write."""
    records = [rec(n, flag_status="flagged") for n in range(1, LARGE + 1)]
    with _large_workspace(tmp_path, monkeypatch, records):
        operator = Operator(migrated_engine, capsys)
        # Before MS1 and MS2: no signal rows and no status rows.
        _large_snapshot(operator, recompute=False, signals=False)
        assert _status_counts(operator)["communication_status_messages"] == 0
        code, report, _ = operator("rederive", "--signals")
        added = report["counts"]["signal_rows_added"]
        assert (code, added) == (cli.EXIT_OK, LARGE), report["counts"]
        assert _status_by_basis(operator) == dict(
            [(("waiting_on_me", "outlook"), LARGE), OWNER_SENT]
        )


def test_a_restatus_batch_above_the_bind_limit(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two conversations of LARGE / 2 + 100 messages each: one batch, every row written."""
    half = LARGE // 2 + 100
    records = [rec(n, conv=f"conv-big-{n % 2}") for n in range(1, 2 * half + 1)]
    with _large_workspace(tmp_path, monkeypatch, records):
        operator = Operator(migrated_engine, capsys)
        _large_snapshot(operator, recompute=False, signals=True)
        code, report, _ = operator("restatus")
        assert code == cli.EXIT_OK, report
        counts = report["counts"]
        assert (counts["keys_checked"], counts["batches_failed"]) == (3, 0)
        assert (counts["messages_written"], counts["conversations_written"]) == (2 * half + 1, 3)
        assert counts["full_pass_recorded"] == 1
        expected = dict([(("waiting_on_me", "inferred"), 2 * half), OWNER_SENT])
        assert _status_by_basis(operator) == expected
        code, verify, _ = operator("restatus", "--verify")
        assert (code, verify["complete"], verify["counts"]["verify_mismatches"]) == (
            cli.EXIT_OK,
            True,
            0,
        )


#: More keys than an expanding `IN (...)` could bind.
MANY: Final = 70_000


def test_every_status_key_read_binds_one_parameter(migrated_engine: Engine) -> None:
    """Each MS2 read by key takes `= ANY(:array)`: MANY keys is one statement, no error."""
    principal = FAKE_P
    ids = [f"cmsg_{n:026d}" for n in range(MANY)]
    with migrated_engine.connect() as connection:
        repository = SqlCommunicationsRepository(connection)
        assert repository.list_status_facts(principal, conversation_ids=ids, message_ids=ids) == ()
        assert repository.list_status_signals(principal, ids) == ()
        assert repository.list_messages_linking_to(principal, ids) == ()
        assert repository.list_message_keys_by_message_id(principal, ids) == ()
        assert repository.list_message_statuses(principal, ids) == ()
        assert repository.list_conversation_statuses(principal, ids) == ()
        assert repository.list_status_views(principal, ids) == ()


# ---- WP-MS2 C1 F2: adversarial stage-B parity, against the displayed status too -------------

CAROL: Final = "carol@example.org"
#: R1's shapes: an earlier waiting message then a later non-waiting one (T1); members at
#: equal times with different statuses (T3); an automated sender's waiting, then a later
#: message (T4); automated-sender pairs at equal times (T5).
DAY_19: Final = [
    rec(20, conv="conv-T1", when="2026-11-19T09:00:00Z", flag_status="flagged"),
    rec(
        21,
        folder="sent",
        sender=OWNER,
        to=(ALICE,),
        subject="RE: Budget",
        conv="conv-T1",
        when="2026-11-19T10:00:00Z",
    ),
    rec(24, conv="conv-T3", to=(CAROL,), cc=(OWNER,), when="2026-11-19T09:00:00Z"),
    rec(25, conv="conv-T3", to=("all-staff@example.org",), when="2026-11-19T09:00:00Z"),
    rec(26, conv="conv-T4", sender=BOT, when="2026-11-19T09:00:00Z"),
    rec(27, conv="conv-T4", to=(CAROL,), cc=(OWNER,), when="2026-11-19T10:00:00Z"),
    rec(28, conv="conv-T5", sender=BOT, when="2026-11-19T09:00:00Z"),
    rec(29, conv="conv-T5", sender=BOT, when="2026-11-19T09:00:00Z", subject="Other"),
    rec(30, conv="conv-T6", sender=BOT, when="2026-11-19T09:00:00Z"),
    rec(31, conv="conv-T6", sender=ALICE, when="2026-11-19T09:00:00Z", subject="Other"),
]


@pytest.mark.parametrize("automated", [(), (BOT,), (BOT, ALICE)])
def test_sql_filter_python_finalize_and_the_displayed_status_agree_on_adversarial_shapes(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    automated: tuple[str, ...],
) -> None:
    files = dict(FILES)
    files["20261119-comms.json"] = s.encode(
        s.publication(DAY_19, _window(19), rich=True, version="2.1.0")
    )
    root = _files_workspace(tmp_path, monkeypatch, files)
    try:
        operator = Operator(migrated_engine, capsys)
        code, report, _ = operator("backfill", "--source", _admit(operator))
        assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 3)
        principal = _principal(migrated_engine)
        assert operator("restatus")[0] == cli.EXIT_OK
        final = _python_final(migrated_engine, principal, frozenset(automated))
        reads = CommunicationsReads(
            unit_of_work=ingest_unit_of_work(migrated_engine), automated_senders=automated
        )
        whole = reads.search(principal, SearchRequest(collapse="none", limit=50))
        assert whole.status_state.state == "ready" and whole.next_cursor is None
        shown: dict[str, str] = {}
        for result in whole.results:
            assert result.status is not None and result.status.conversation is not None
            shown[result.message_id] = result.status.conversation.status
        assert shown == final and len(final) == 11 + len(DAY_19)
        bad = {}
        for status in MailStatus:
            want = {m for m, value in final.items() if value == status.value}
            got = _sql_filtered(migrated_engine, principal, (status.value,), automated)
            page = reads.search(
                principal, SearchRequest(collapse="none", limit=50, status=(status.value,))
            )
            filtered = {r.message_id for r in page.results}
            if got != want or filtered != want:
                bad[status.value] = (sorted(got ^ want), sorted(filtered ^ want))
        assert not bad, bad
        # The shapes are present: T1 waits although its latest member does not.
        by_number = _by_number(migrated_engine)
        assert by_number[20][0] == "waiting_on_me" and by_number[21][0] == "waiting_on_others"
        assert by_number[24][0] != by_number[25][0]
        assert by_number[30][0] == by_number[31][0] == "waiting_on_me"
    finally:
        _unlock(root)
