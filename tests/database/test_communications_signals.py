"""WP-MS1: the collector 2.1 signals end to end on PostgreSQL (D0 sections 3, 4 and 7).

The `database` tier, on a disposable head-migrated clone, through
`apps.cli.communications_ingest.main` exactly as an operator runs it, over a
read-only workspace directory. Proved here:

* **ingest** -- a 2.1.0 file leaves one signal row per signalled observation
  (the out-of-window supplementary one included) and one pass row, beside a
  2.0.0 file's pass with none; the stored values; the `aggregate` counts (that
  signals leave observations, messages and coverage as a plain copy leaves
  them is the FAST `test_communications_signals_ingest.py`);
* **`rederive --signals`** -- over snapshots ingested as before WP-MS1 (no
  signal or pass row): the dry run writes nothing; `--limit` defers and a
  second run resumes; a rerun writes nothing; `lock_held` while another
  session holds `COMMS_INGEST_LOCK_KEY`; a changed file stays due (exit 3);
* **fake parity** -- the in-memory repository and the SQL one give the same
  observations, signal rows, passes and due sets for the same files, and the
  backfilled rows equal the rows the ingest itself writes.

Synthetic only.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from apps.cli import communications_ingest as cli
from sqlalchemy import Engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from my_pa.application import communications_ingest as ingest_module
from my_pa.application.communications_rederive import CommunicationsRederiver
from my_pa.bootstrap.communications_ingest import parse_for_ingestion
from my_pa.contracts.ports import CommunicationObservationSignalsRecord, CommunicationsRepository
from my_pa.domain.communications.model import SIGNALS_VERSION
from my_pa.infrastructure.communications.evidence_v2 import MAX_PUBLICATION_BYTES
from my_pa.infrastructure.jobs.cycle_scheduler import COMMS_INGEST_LOCK_KEY
from my_pa.infrastructure.persistence.communications import SqlCommunicationsRepository
from my_pa.infrastructure.persistence.tables import communication_observation_signals
from tests.database.test_communications_ingest_cli import COMMS_TABLES, Operator, _lock, _unlock
from tests.fixtures.communications_evidence import synthetic as s
from tests.unit.communications_ingest_fakes import (
    FakeCommunications,
    signal_row_violations,
    unit_of_work_factory,
)
from tests.unit.test_communications_ingest import P as FAKE_P
from tests.unit.test_communications_ingest import Scene

pytestmark = pytest.mark.database

FOLDER: Final = "My PA/Daily Intelligence/communications"
SIGNAL_TABLES: Final = ("communication_observation_signals", "communication_signal_passes")


def _window(day: int) -> dict[str, Any]:
    return s.window(
        f"2026-11-{day:02d}T05:00:00Z", f"2026-11-{day + 1:02d}T04:59:59Z", 24, "weekday_prior_24h"
    )


SIGNALLED: Final = s.SIGNALS_COMMITTED["signals_publication.json"]()
FILES: Final = {
    "20261116-comms.json": s.encode(
        s.publication([s.message(400, selected="2026-11-16T12:00:00Z")], _window(16))
    ),
    "20261117-comms.json": s.encode(SIGNALLED),
    "20261118-comms.json": s.encode(
        s.publication(
            [
                s.with_signals(
                    s.message(410, selected="2026-11-18T12:00:00Z"), flag_status="complete"
                ),
                s.with_signals(
                    s.message(300, selected="2026-11-17T09:00:00Z"),
                    flag_status="complete",
                    modified="2026-11-18T07:00:00Z",
                    supplementary=True,
                ),
            ],
            _window(18),
            version="2.1.0",
        )
    ),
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


def _backfill(operator: Operator, source: str, *, before_ms1: bool = False) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as patch:
        if before_ms1:
            patch.setattr(ingest_module._Apply, "write_signals", lambda self: None)
        code, report, _ = operator("backfill", "--source", source)
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 3), report
    return report


def _rows(engine: Engine, sql: str) -> list[tuple[Any, ...]]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(text(sql))]


def _signal_rows(engine: Engine) -> list[tuple[Any, ...]]:
    return sorted(
        _rows(
            engine,
            "SELECT n.file_sha256, o.record_ordinal, o.classification, g.signals_version,"
            " g.last_verb, g.last_verb_state, g.last_verb_utc, g.last_verb_time_state,"
            " g.item_modified_utc, g.item_modified_state, g.flag_status, g.flag_state,"
            " g.flag_start_utc, g.flag_due_utc, g.flag_completed_utc, g.conversation_index_hex,"
            " g.in_reply_to, g.reference_ids, g.supplementary"
            " FROM knowledge.communication_observation_signals g"
            " JOIN knowledge.communication_observations o USING (principal_id, observation_id)"
            " JOIN knowledge.ingest_snapshots n ON n.principal_id = o.principal_id"
            "  AND n.snapshot_id = o.snapshot_id",
        ),
        key=repr,
    )


def _passes(engine: Engine) -> list[tuple[Any, ...]]:
    return sorted(
        _rows(
            engine,
            "SELECT n.file_sha256, p.signals_version, p.observations_with_signals"
            " FROM knowledge.communication_signal_passes p"
            " JOIN knowledge.ingest_snapshots n USING (principal_id, snapshot_id)",
        )
    )


def _counts(operator: Operator) -> dict[str, int]:
    counts = operator.counts()
    for table in SIGNAL_TABLES:
        counts[table] = operator.scalar(f"SELECT count(*) FROM knowledge.{table}")  # noqa: S608
    return counts


# ---- ingest ---------------------------------------------------------------------------


def test_the_ingest_stores_signal_and_pass_rows_in_the_snapshot_transaction(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    source = _admit(operator)
    report = _backfill(operator, source)
    assert report["counts"]["observation_signals_added"] == 7
    assert report["counts"]["records_supplementary"] == 2
    rows = _signal_rows(migrated_engine)
    assert len(rows) == 7
    by_key = {(row[0], row[1]): row for row in rows}
    signalled = hashlib.sha256(FILES["20261117-comms.json"]).hexdigest()
    # The out-of-window supplementary record of the 2.1.0 file.
    out_of_window = by_key[(signalled, 5)]
    assert (out_of_window[2], out_of_window[4], out_of_window[18]) == ("out_of_window", 108, True)
    flagged = by_key[(signalled, 0)]
    assert (flagged[10], flagged[11], flagged[5]) == ("flagged", "present", "absent")
    threaded = by_key[(signalled, 1)]
    assert threaded[16] == "<synthetic-0300@example.invalid>"
    assert threaded[17] == ["<synthetic-0300@example.invalid>"]
    assert len(threaded[15]) == 54
    malformed = by_key[(signalled, 3)]
    assert (malformed[4], malformed[5], malformed[10], malformed[11]) == (
        None,
        "invalid",
        None,
        "unrecognized",
    )
    assert {row[3] for row in rows} == {SIGNALS_VERSION}
    passes = _passes(migrated_engine)
    assert sorted(p[2] for p in passes) == [0, 2, 5]
    # No signal for a record without a signal key (ordinal 4 of the 2.1.0 file).
    assert (signalled, 4) not in by_key

    code, aggregate, raw = operator("aggregate", "--source", source)
    assert code == cli.EXIT_OK
    signals = aggregate["signals"]
    assert (signals["rows"], signals["supplementary"]) == (7, 2)
    assert signals["by_last_verb"] == {
        "absent": 2,
        "forward": 1,
        "invalid": 1,
        "reply": 2,
        "reply_to_folder": 1,
    }
    assert signals["by_flag"] == {
        "complete": 3,
        "flagged": 1,
        "not_flagged": 2,
        "unrecognized": 1,
    }
    assert (signals["snapshots_with_pass"], signals["snapshots_without_pass"]) == (3, 0)
    for forbidden in ("synthetic-0300", "example.invalid", "Synthetic subject", "reply_headers"):
        assert forbidden not in raw


# ---- rederive --signals ----------------------------------------------------------------


def test_rederive_signals_backfills_resumes_and_reruns_as_a_no_op(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    source = _admit(operator)
    _backfill(operator, source, before_ms1=True)
    assert _signal_rows(migrated_engine) == [] and _passes(migrated_engine) == []
    observations = _rows(migrated_engine, "SELECT * FROM knowledge.communication_observations")

    before = _counts(operator)
    code, dry, raw_dry = operator("rederive", "--signals", "--dry-run")
    assert (code, dry["dry_run"], dry["counts"]["snapshots_checked"]) == (cli.EXIT_OK, True, 3)
    assert _counts(operator) == before

    code, first, raw_first = operator("rederive", "--signals", "--source", source, "--limit", "2")
    assert code == cli.EXIT_OK, first
    assert (first["counts"]["snapshots_backfilled"], first["counts"]["snapshots_deferred"]) == (
        2,
        1,
    )
    code, second, raw_second = operator("rederive", "--signals")
    assert (code, second["counts"]["snapshots_backfilled"]) == (cli.EXIT_OK, 1)
    assert first["counts"]["signal_rows_added"] + second["counts"]["signal_rows_added"] == 7
    assert sorted(p[2] for p in _passes(migrated_engine)) == [0, 2, 5]
    assert _rows(migrated_engine, "SELECT * FROM knowledge.communication_observations") == (
        observations
    )

    done = _counts(operator)
    code, again, raw_again = operator("rederive", "--signals")
    assert (code, again["counts"]["snapshots_checked"]) == (cli.EXIT_OK, 0)
    assert _counts(operator) == done
    assert {t: done[t] for t in COMMS_TABLES} == {t: before[t] for t in COMMS_TABLES}

    url = make_url(os.environ["MY_PA_DATABASE_URL"])
    for output in (raw_dry, raw_first, raw_second, raw_again):
        assert "synthetic" not in output.lower()
        assert "Daily Intelligence" not in output
        assert str(url.host) not in output
        assert str(workspace) not in output


def test_rederive_signals_refuses_lock_held_and_a_changed_file_stays_due(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    operator = Operator(migrated_engine, capsys)
    _backfill(operator, _admit(operator), before_ms1=True)
    before = _counts(operator)
    with migrated_engine.connect() as holder:
        assert holder.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": COMMS_INGEST_LOCK_KEY}
        ).scalar_one()
        holder.commit()
        try:
            assert operator("rederive", "--signals")[:2] == (
                cli.EXIT_REFUSED,
                {"command": "rederive", "refused": "lock_held"},
            )
            code, dry, _ = operator("rederive", "--signals", "--dry-run")  # takes no lock
            assert (code, dry["counts"]["snapshots_checked"]) == (cli.EXIT_OK, 3)
            assert _counts(operator) == before
        finally:
            holder.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": COMMS_INGEST_LOCK_KEY})
            holder.commit()
    path = workspace / FOLDER / "20261117-comms.json"
    _unlock(workspace)
    path.write_bytes(FILES["20261117-comms.json"].replace(b"flagged", b"complete"))
    _lock(workspace)
    code, out, _ = operator("rederive", "--signals")
    assert code == cli.EXIT_RUN_INCOMPLETE
    assert (out["counts"]["snapshots_unavailable"], out["counts"]["snapshots_backfilled"]) == (1, 2)
    code, again, _ = operator("rederive", "--signals", "--dry-run")
    assert again["counts"]["snapshots_checked"] == 1
    _unlock(workspace)
    path.write_bytes(FILES["20261117-comms.json"])
    _lock(workspace)
    code, restored, _ = operator("rederive", "--signals")
    assert (code, restored["counts"]["signal_rows_added"]) == (cli.EXIT_OK, 5)


# ---- fake parity -------------------------------------------------------------------------


def test_the_fake_repository_agrees_with_the_sql_one(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The same files through the in-memory world and through PostgreSQL: same rows and due sets."""
    operator = Operator(migrated_engine, capsys)
    _backfill(operator, _admit(operator), before_ms1=True)
    scene = Scene()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ingest_module._Apply, "write_signals", lambda self: None)
        for name, data in FILES.items():
            scene.ingest(name, data)
    fake = FakeCommunications(scene.world)
    ((principal,),) = _rows(
        migrated_engine, "SELECT DISTINCT principal_id FROM knowledge.ingest_snapshots"
    )

    def due(
        repository: CommunicationsRepository, principal_id: str, digests: dict[str, str]
    ) -> list[str]:
        found = repository.list_signal_pass_due(
            principal_id, signals_version=SIGNALS_VERSION, limit=10
        )
        assert repository.count_signal_pass_due(
            principal_id, signals_version=SIGNALS_VERSION
        ) == len(found)
        return sorted(digests[snapshot_id] for snapshot_id in found)

    sql_digests = dict(
        _rows(migrated_engine, "SELECT snapshot_id, file_sha256 FROM knowledge.ingest_snapshots")
    )
    fake_digests = {k[1]: v.file_sha256 for k, v in scene.world.snapshots.items()}
    with migrated_engine.connect() as connection:
        sql = SqlCommunicationsRepository(connection)
        assert due(sql, principal, sql_digests) == due(fake, FAKE_P, fake_digests)
        for snapshot_id, digest in sql_digests.items():
            fake_id = next(k for k, v in fake_digests.items() if v == digest)
            sql_obs = sql.list_snapshot_observations(principal, snapshot_id)
            fake_obs = fake.list_snapshot_observations(FAKE_P, fake_id)
            assert [(o.record_ordinal, o.classification, o.body_sha256) for o in sql_obs] == [
                (o.record_ordinal, o.classification, o.body_sha256) for o in fake_obs
            ]
            assert sql.has_signal_pass(principal, snapshot_id, SIGNALS_VERSION) is False
            assert fake.has_signal_pass(FAKE_P, fake_id, SIGNALS_VERSION) is False

    assert operator("rederive", "--signals")[0] == cli.EXIT_OK
    CommunicationsRederiver(
        unit_of_work=unit_of_work_factory(scene.world),
        stores=lambda _workspace: scene.store,
        parse=parse_for_ingestion,
        max_bytes=MAX_PUBLICATION_BYTES,
    ).rederive_signals(FAKE_P)

    def stored(
        repository: CommunicationsRepository, principal_id: str, digests: dict[str, str]
    ) -> list[tuple[Any, ...]]:
        rows = []
        for snapshot_id, digest in digests.items():
            ordinal = {
                o.observation_id: o.record_ordinal
                for o in repository.list_snapshot_observations(principal_id, snapshot_id)
            }
            for row in repository.list_observation_signals(principal_id, snapshot_id):
                values = {
                    k: getattr(row, k)
                    for k in row.__dataclass_fields__
                    if k not in {"observation_id", "recorded_at"}
                }
                rows.append((digest, ordinal[row.observation_id], repr(sorted(values.items()))))
        return sorted(rows)

    with migrated_engine.connect() as connection:
        sql = SqlCommunicationsRepository(connection)
        sql_rows = stored(sql, principal, sql_digests)
        assert sql_rows == stored(fake, FAKE_P, fake_digests)
        assert len(sql_rows) == 7
        assert due(sql, principal, sql_digests) == due(fake, FAKE_P, fake_digests) == []
    # The backfilled rows are the rows the ingest itself writes.
    direct = Scene()
    for name, data in FILES.items():
        direct.ingest(name, data)
    direct_digests = {k[1]: v.file_sha256 for k, v in direct.world.snapshots.items()}
    assert stored(FakeCommunications(direct.world), FAKE_P, direct_digests) == sql_rows


# ---- corrective cycle 1 (rulings F2 and F3) -------------------------------------------


def test_unprintable_message_ids_ingest_on_postgresql_with_no_value_stored(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling F2: NUL, a lone surrogate, a control character and non-ASCII in
    `in_reply_to` or a `references` token: the snapshot ingests, nothing of them is stored."""
    record = s.with_signals(
        s.message(500, selected="2026-11-19T12:00:00Z"),
        in_reply_to="<a\x00b@example.invalid>",
        references=[
            "<a\ud800b@example.invalid>",
            "<a\x07b@example.invalid>",
            "<café@example.invalid>",
        ],
    )
    data = json.dumps(s.publication([record], _window(19), version="2.1.0")).encode()
    _unlock(workspace)
    for name in list(FILES):
        (workspace / FOLDER / name).unlink()
    (workspace / FOLDER / "20261119-comms.json").write_bytes(data)
    _lock(workspace)
    operator = Operator(migrated_engine, capsys)
    code, report, _ = operator("backfill", "--source", _admit(operator))
    assert (code, report["counts"]["snapshots_ingested"]) == (cli.EXIT_OK, 1), report
    assert _rows(
        migrated_engine,
        "SELECT in_reply_to, reference_ids FROM knowledge.communication_observation_signals",
    ) == [(None, None)]


def _valid_row(observation_id: str) -> CommunicationObservationSignalsRecord:
    return CommunicationObservationSignalsRecord(
        observation_id=observation_id,
        signals_version=SIGNALS_VERSION,
        last_verb=102,
        last_verb_state="present",
        last_verb_utc=WHEN,
        last_verb_time_state="present",
        item_modified_utc=WHEN,
        item_modified_state="present",
        flag_status="flagged",
        flag_state="present",
        flag_start_utc=None,
        flag_due_utc=None,
        flag_completed_utc=None,
        conversation_index_hex="0" * 54,
        in_reply_to="<parent@example.invalid>",
        references=("<parent@example.invalid>",),
        supplementary=False,
        recorded_at=WHEN,
        unique_body_new_only=True,
        unique_body_truncated_at_quote=None,
    )


WHEN: Final = datetime(2026, 11, 29, 12, tzinfo=UTC)
#: One row per CHECK of the signals table (and two accepted shapes), each a
#: change of `_valid_row`: the fake and PostgreSQL must agree on every one.
CHECK_CASES: Final[dict[str, dict[str, object]]] = {
    "valid": {},
    "valid_nulls": {
        "last_verb": None,
        "last_verb_state": "absent",
        "last_verb_utc": None,
        "last_verb_time_state": "invalid",
        "item_modified_utc": None,
        "item_modified_state": "absent",
        "flag_status": None,
        "flag_state": "unrecognized",
        "conversation_index_hex": None,
        "in_reply_to": None,
        "references": (),
        "unique_body_new_only": None,
        "unique_body_truncated_at_quote": False,
    },
    "version": {"signals_version": "comms_signals_v2"},
    "verb_state": {"last_verb_state": "maybe", "last_verb": None},
    "verb_time_state": {"last_verb_time_state": "maybe", "last_verb_utc": None},
    "modified_state": {"item_modified_state": "maybe", "item_modified_utc": None},
    "flag_status": {"flag_status": "notFlagged"},
    "flag_state": {"flag_state": "maybe", "flag_status": None},
    "verb_pair_value": {"last_verb_state": "absent"},
    "verb_pair_state": {"last_verb": None},
    "verb_time_pair": {"last_verb_time_state": "invalid"},
    "modified_pair": {"item_modified_utc": None},
    "flag_pair_value": {"flag_state": "unrecognized"},
    "flag_pair_state": {"flag_status": None},
    "index_upper": {"conversation_index_hex": "A" * 44},
    "index_blocks": {"conversation_index_hex": "0" * 46},
    "index_short": {"conversation_index_hex": "0" * 42},
    "index_long": {"conversation_index_hex": "0" * 4104},
    "in_reply_to_empty": {"in_reply_to": ""},
    "in_reply_to_long": {"in_reply_to": "x" * 999},
    "references_101": {"references": tuple(f"<r{n}@example.invalid>" for n in range(101))},
}


def test_the_fake_models_every_signals_check_as_postgresql_does(
    migrated_engine: Engine, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling F3: for every CHECK, the fake refuses (by name) exactly when PostgreSQL does."""
    operator = Operator(migrated_engine, capsys)
    _backfill(operator, _admit(operator), before_ms1=True)
    ((principal, observation_id),) = _rows(
        migrated_engine,
        "SELECT principal_id, observation_id FROM knowledge.communication_observations"
        " ORDER BY observation_id LIMIT 1",
    )
    sql_names = {
        str(c.name)
        for c in communication_observation_signals.constraints
        if type(c).__name__ == "CheckConstraint"
    } - {"observation_id_is_an_opaque_identifier", "principal_id_is_an_opaque_identifier"}
    covered: set[str] = set()
    for case, changes in CHECK_CASES.items():
        row = replace(_valid_row(observation_id), **changes)  # type: ignore[arg-type]
        fake = signal_row_violations(row)
        with migrated_engine.connect() as connection:
            transaction = connection.begin()
            try:
                SqlCommunicationsRepository(connection).insert_observation_signals(principal, [row])
                refused = None
            except DBAPIError as error:
                diag = getattr(error.orig, "diag", None)
                refused = None if diag is None else diag.constraint_name
                assert refused is not None, case
            finally:
                transaction.rollback()
        assert (fake[0] if fake else None) == refused, case
        if refused is not None:
            assert fake == [refused], case  # each case breaks exactly one CHECK
            covered.add(refused)
    assert covered == sql_names
