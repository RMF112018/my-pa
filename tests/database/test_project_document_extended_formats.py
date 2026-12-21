"""WP-PDI-25 on PostgreSQL with every CHECK in place: extraction and classification ON.

The extended formats' rows are written through the real stores into the migrated
schema (revision a5423d559790), never a stand-in store: the constraint lists,
the switch, resumed containers, and the readers that choose one job per file.
Synthetic.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError

import tests.database.test_project_document_extraction as base
from my_pa.domain.project_documents.extraction import EXTRACTORS
from my_pa.infrastructure.persistence.project_document_classification import (
    SqlProjectDocumentClassificationReads,
)
from my_pa.infrastructure.persistence.project_document_content_writer import (
    SqlProjectDocumentContentWriterStore,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    project_document_classification_jobs,
    project_document_classification_values,
)
from tests.database.test_project_document_classification import CWorld
from tests.database.test_project_document_extraction import XWorld
from tests.database.test_project_document_extraction import xworld as xworld
from tests.database.test_project_document_extraction_checkpoints_migration import (
    _checkpoint,
    _job,
)
from tests.database.test_project_document_extraction_checkpoints_migration import (
    empty_engine as empty_engine,
)
from tests.database.test_project_document_mirror import TEAM as TEAM_DRIVE
from tests.database.test_project_document_mirror import g
from tests.database.test_project_documents import PRINCIPAL
from tests.pdi_publication_samples import Item
from tests.unit.pdi_extended_samples import msg_bytes, zip_bytes
from tests.unit.test_project_document_extraction import xlsx

pytestmark = pytest.mark.database

ROOT: Final = Path(__file__).resolve().parents[2]
REVISION: Final = "a5423d559790"
PARENT: Final = "36fbb2ff93b7"
#: The seven CHECKs that name the known extractors, and whether each admits `none`.
CHECKS: Final = {
    "a_pdi_extraction_job_extractor_is_known": True,
    "a_pdi_extraction_attempt_extractor_is_known": True,
    "a_pdi_extraction_passage_extractor_is_known": True,
    "a_pdi_extraction_checkpoint_is_paged": False,
    "a_pdi_classification_job_extractor_is_known": True,
    "a_pdi_classification_attempt_extractor_is_known": True,
    "a_pdi_classification_value_extractor_is_known": True,
}

MACRO: Final = xlsx(
    '<row r="1"><c r="A1" t="inlineStr"><is><t>Synthetic sheet pile proposal</t></is></c></row>'
)
JSON: Final = b'{"note": "synthetic sheet pile proposal"}'
ZIP: Final = zip_bytes({"a.txt": b"synthetic sheet pile proposal", "b/c.txt": b"two"})
MSG: Final = msg_bytes()
#: item -> (library-relative path, bytes, the extractor it is routed to when ON).
NEW: Final = {
    "XM-1": ("A/m.xlsm", MACRO, "xlsm"),
    "JS-1": ("A/d.json", JSON, "markup"),
    "ZP-1": ("A/z.zip", ZIP, "zip"),
    "MS-1": ("A/m.msg", MSG, "msg"),
    # The same bytes under a suffix read before: one more job of the same digest.
    "TX-1": ("A/z-notes.txt", JSON, "text"),
}


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def eworld(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[CWorld]:
    """The synthetic library with one file of several extended formats, all bound."""
    added = {path: (data, g(31 + n, 1), data) for n, (path, data, _id) in enumerate(NEW.values())}
    items = tuple(
        Item(item, "Team/" + path, g(31 + n, 1))
        for n, (item, (path, _data, _id)) in enumerate(NEW.items())
    )
    monkeypatch.setattr(base, "TEAM", {**base.TEAM, **added})
    monkeypatch.setattr(base, "TEAM_ITEMS", (*base.TEAM_ITEMS, *items))
    x: XWorld = request.getfixturevalue("xworld")
    yield CWorld(x)


def _constraints(engine: Engine) -> dict[str, str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) AS body FROM pg_constraint "
                "WHERE contype = 'c' AND pg_get_constraintdef(oid) LIKE '%extractor_id%'"
            )
        ).all()
    return {row.conname: row.body for row in rows}


def _native(world: CWorld, item: str) -> str | None:
    with world.engine.connect() as connection:
        record = SqlProjectDocumentClassificationReads(connection).current_classification(
            PRINCIPAL, world.x.world.project_id, TEAM_DRIVE, item
        )
    return None if record is None else record.extractor_id


# --- the constraint lists (B1) ----------------------------------------------------------


def test_every_extractor_list_in_the_schema_is_the_domains(migrated_engine: Engine) -> None:
    """An extractor added to `EXTRACTORS` without a migration stops every pass."""
    found = {
        name: frozenset(re.findall(r"'([a-z]+)'::text", body))
        for name, body in _constraints(migrated_engine).items()
        if "'docx'" in body
    }
    everything = frozenset(EXTRACTORS)
    assert found == {
        name: everything if with_none else everything - {"none"}
        for name, with_none in CHECKS.items()
    }


def test_the_switch_on_extracts_and_classifies_under_every_constraint(eworld: CWorld) -> None:
    counts = eworld.x.run(extended_formats=True)
    states = eworld.x.by_extractor()
    for _item, (_path, _data, extractor) in NEW.items():
        assert states[extractor] == [("staged", None)]
        assert eworld.x.passages(extractor)
    # The documents that were read before are read beside them.
    assert ("staged", None) in states["pdf"]
    assert counts["job_staged"] >= len(NEW) + 4
    classified = eworld.run(extended_formats=True)
    assert classified["enqueued"] > 0
    rows = eworld.by_extractor()
    for _item, (_path, _data, extractor) in NEW.items():
        assert [(row[0], row[1]) for row in rows[extractor]] == [("classified", "content")]
    with eworld.engine.connect() as connection:
        table = project_document_classification_values
        written = set(connection.execute(select(table.c.extractor_id)).scalars())
    assert written & {extractor for _p, _d, extractor in NEW.values()}


def test_the_downgrade_refuses_while_a_row_of_an_extended_format_exists(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), PARENT)
    _job(empty_engine)
    jobs = "knowledge.project_document_extraction_jobs"
    checkpoints = "knowledge.project_document_extraction_checkpoints"

    def run(statement: str) -> None:
        with empty_engine.begin() as connection:
            connection.execute(text(statement))

    with pytest.raises(DBAPIError, match="a_pdi_extraction_job_extractor_is_known"):
        run(f"UPDATE {jobs} SET extractor_id = 'zip'")  # noqa: S608
    before = _constraints(empty_engine)
    command.upgrade(_config(), REVISION)
    run(f"UPDATE {jobs} SET extractor_id = 'zip'")  # noqa: S608
    run(_checkpoint(extractor="zip"))
    with pytest.raises(DBAPIError, match="refusing to downgrade a5423d559790"):
        command.downgrade(_config(), PARENT)
    with empty_engine.connect() as connection:
        assert connection.execute(text(f"SELECT count(*) FROM {checkpoints}")).scalar() == 1  # noqa: S608
    run(f"DELETE FROM {checkpoints}")  # noqa: S608
    with pytest.raises(DBAPIError, match="refusing to downgrade a5423d559790"):
        command.downgrade(_config(), PARENT)  # the job row alone refuses too
    run(f"UPDATE {jobs} SET extractor_id = 'pdf'")  # noqa: S608
    command.downgrade(_config(), PARENT)
    assert _constraints(empty_engine) == before


# --- one job per file (B8, S1) ----------------------------------------------------------


def test_a_newly_routed_file_is_shown_by_its_own_extractor_never_its_old_none_job(
    eworld: CWorld,
) -> None:
    eworld.x.run()
    eworld.run()
    # The .json holds the .txt's bytes: until it has its own job, that text stands.
    assert {item: _native(eworld, item) for item in NEW} == {
        **dict.fromkeys(NEW, "none"),
        "JS-1": "text",
        "TX-1": "text",
    }
    eworld.x.run(extended_formats=True)
    eworld.run(extended_formats=True)
    # Both jobs are there; the reader takes the route's, whichever sorts first.
    table = project_document_classification_jobs
    with eworld.engine.connect() as connection:
        ids = set(connection.execute(select(table.c.extractor_id)).scalars())
        assert {"none", "xlsm", "zip"} <= ids
        reads = SqlProjectDocumentClassificationReads(connection)
        coverage = reads.classification_coverage(PRINCIPAL, eworld.x.world.project_id)
    assert {item: _native(eworld, item) for item in NEW} == {
        item: extractor for item, (_path, _data, extractor) in NEW.items()
    }
    # Only the drawing is still unsupported.
    assert coverage is not None
    assert coverage.native_by_status["unsupported"] == 1


def test_health_counts_a_file_once_by_its_new_job(eworld: CWorld) -> None:
    def health() -> Any:  # noqa: ANN401
        with eworld.engine.connect() as connection:
            return SqlProjectDocumentReads(connection).consumer_health(
                PRINCIPAL, eworld.x.world.project_id
            )

    eworld.x.run()
    eworld.run()
    before = health()
    # Four new formats less the .json, whose bytes the .txt's job already reads.
    assert before.extraction.by_status["unsupported"] == 4
    eworld.x.run(extended_formats=True)
    eworld.run(extended_formats=True)
    after = health()
    assert after.extraction.by_status["unsupported"] == 1  # the drawing alone
    assert "macro_enabled_format" in before.extraction.reasons
    assert "macro_enabled_format" not in after.extraction.reasons
    # One job a file, and one more for the .json beside its .txt twin.
    one_more = 1
    assert (
        sum(after.extraction.by_status.values())
        == sum(before.extraction.by_status.values()) + one_more
    )
    assert (
        sum(after.classification.by_status.values())
        == sum(before.classification.by_status.values()) + one_more
    )


def test_the_content_writer_takes_one_candidate_a_file_from_its_own_route(eworld: CWorld) -> None:
    eworld.x.run(extended_formats=True)
    with eworld.engine.connect() as connection:
        found = SqlProjectDocumentContentWriterStore(connection).candidates(
            PRINCIPAL, eworld.x.world.project_id
        )
    taken = {c.item_id: c.extractor_id for c in found}
    assert len(taken) == len(found)
    assert {item: taken[item] for item in NEW} == {
        item: extractor for item, (_path, _data, extractor) in NEW.items()
    }
