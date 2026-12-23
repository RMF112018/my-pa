"""WP-NIX-5: the MasterFormat catalog tables, the loader CLI and the store read.

The revision (`ec898bdc44f6`) creates `masterformat_editions` and
`masterformat_codes` with their closed checks and drops both on downgrade.
`load-csi` refuses another database and a malformed file with a closed code,
writes nothing then, and replaces an edition whole on reload; the store reads
the latest edition back as the same catalog. Synthetic list only.
"""

from __future__ import annotations

import io
import json
from typing import Final

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from my_pa.bootstrap import project_document_classification as cli
from my_pa.infrastructure.persistence.masterformat import read_catalog
from my_pa.infrastructure.persistence.tables import masterformat_codes, masterformat_editions
from tests.database.test_project_document_native_roots import _config
from tests.database.test_project_document_native_roots import empty_engine as empty_engine
from tests.project_document_csi_samples import EDITION, catalog, catalog_csv

pytestmark = pytest.mark.database

_TABLES: Final = (
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'knowledge' "
    "AND table_name IN ('masterformat_editions', 'masterformat_codes')"
)


def _scalar(engine: Engine, statement: str) -> object:
    with engine.connect() as connection:
        return connection.execute(text(statement)).scalar_one()


@pytest.mark.migration_edge
def test_the_revision_creates_both_tables_with_their_checks_and_drops_them(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), "ec898bdc44f6")
    assert _scalar(empty_engine, _TABLES) == 2
    with empty_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO knowledge.masterformat_editions VALUES "
                "('synthetic-2016', repeat('a', 64), 1, now())"
            )
        )
        connection.execute(
            text(
                "INSERT INTO knowledge.masterformat_codes VALUES "
                "('synthetic-2016', '09 21 16.23', 'Shaft Wall', 5, '09', 'Finishes')"
            )
        )
    insert = text(
        "INSERT INTO knowledge.masterformat_codes VALUES (:e, :c, :t, :l, :d, 'Finishes')"
    )
    for edition, code, title, level, division in (
        ("synthetic-2016", "09 21 16", "X", 5, "09"),  # level 5 needs .NN
        ("synthetic-2016", "09 21 16", "X", 4, "08"),  # division is the first pair
        ("synthetic-2016", "9 21 16", "X", 4, "09"),  # code shape
        ("synthetic-2016", "09 21 17", " ", 4, "09"),  # blank title
        ("other-edition", "09 21 18", "X", 4, "09"),  # unknown edition
    ):
        with pytest.raises(IntegrityError), empty_engine.begin() as connection:
            connection.execute(
                insert, {"e": edition, "c": code, "t": title, "l": level, "d": division}
            )
    with pytest.raises(IntegrityError), empty_engine.begin() as connection:
        connection.execute(
            text("INSERT INTO knowledge.masterformat_editions VALUES ('x', 'nothex', 0, now())")
        )
    command.downgrade(_config(), "9d4e1b6a2c70")
    assert _scalar(empty_engine, _TABLES) == 0


def _run(
    argv: list[str],
    url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stdin: bytes = b"",
) -> tuple[int, dict[str, object]]:
    monkeypatch.setenv("MY_PA_DATABASE_URL", url)
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin)))
    code = cli.main(argv)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0])


def _database(url: str) -> str:
    database = make_url(url).database
    assert database is not None
    return database


def test_load_csi_validates_loads_replaces_and_reads_back(
    cloned_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = catalog_csv()
    load = ["load-csi", "--file", "-", "--edition", EDITION, "--expected-database"]
    code, line = _run([*load, "not_this_one"], cloned_database_url, monkeypatch, capsys, raw)
    assert (code, line) == (1, {"refused": "target_mismatch"})
    database = _database(cloned_database_url)
    bad = raw.replace(b"09 30 00,Tiling,2,09", b"09 30 00,Tiling,2,08")
    code, line = _run([*load, database], cloned_database_url, monkeypatch, capsys, bad)
    assert (code, line) == (1, {"refused": "csi_division_mismatch"})
    engine = create_engine(make_url(cloned_database_url))
    try:
        with engine.connect() as connection:
            assert read_catalog(connection) is None
        expected = catalog()
        code, line = _run([*load, database], cloned_database_url, monkeypatch, capsys, raw)
        assert (code, line) == (
            0,
            {
                "edition": EDITION,
                "source_sha256": expected.source_sha256,
                "codes": len(expected.entries),
            },
        )
        # A reload of the same edition replaces it whole: a dropped row is gone.
        smaller = b"\n".join(line for line in raw.split(b"\n") if b"Tiling" not in line)
        code, line = _run([*load, database], cloned_database_url, monkeypatch, capsys, smaller)
        assert code == 0 and line["codes"] == len(expected.entries) - 1
        with engine.connect() as connection:
            loaded = read_catalog(connection)
            assert loaded is not None
            assert loaded.get("09 30 00") is None
            assert loaded.get("09 21 16.23") is not None
            assert loaded.divisions == expected.divisions
            assert (
                connection.execute(
                    select(func.count()).select_from(masterformat_editions)
                ).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    select(func.count()).select_from(masterformat_codes)
                ).scalar_one()
                == len(expected.entries) - 1
            )
    finally:
        engine.dispose()
