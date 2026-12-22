"""WP-PDI-25 on PostgreSQL with every CHECK in place: extraction and classification ON.

The extended formats' rows are written through the real stores into the migrated
schema (revision a5423d559790), never a stand-in store: the constraint lists,
the switch, resumed containers, and the readers that choose one job per file.
Synthetic.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError

import tests.database.test_project_document_extraction as base
from my_pa.application.project_document_extraction import ExtractionSettings
from my_pa.domain.project_documents.extraction import EXTRACTORS, ExtractionLimits
from my_pa.infrastructure.document_extraction import encrypted
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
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
from tests.unit.pdi_converter_harness import office
from tests.unit.pdi_extended_samples import msg_bytes, zip_bytes
from tests.unit.test_project_document_extraction import docx, para, xlsx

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
NEW: Final[dict[str, tuple[str, bytes, str]]] = {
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


@pytest.mark.migration_edge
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


# --- a container over passes (B2, B3, B5) -----------------------------------------------


OLE: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1synthetic legacy bytes"
WALKED: Final = zip_bytes(
    {
        "a.txt": b"first member",
        "in.zip": zip_bytes({"b.txt": b"second", "old.doc": OLE, "c.txt": b"fourth"}),
        "d.txt": b"fifth member",
        "e.txt": b"sixth member",
    }
)


@pytest.fixture
def wworld(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[CWorld]:
    """The library with one archive that takes several passes and holds a member."""
    monkeypatch.setitem(NEW, "ZP-1", ("A/z.zip", WALKED, "zip"))
    yield request.getfixturevalue("eworld")


def _walk_rows(world: CWorld) -> list[tuple[str, str]]:
    """`(kind, state)` of every stored row of the archive, in row order."""
    with world.engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT units->0->>0 AS kind, units->0->>1 AS state, first_page, last_page "
                "FROM knowledge.project_document_extraction_checkpoints "
                "WHERE extractor_id = 'zip' ORDER BY first_page"
            )
        ).all()
    assert [row.first_page for row in rows] == list(range(1, len(rows) + 1))
    assert all(row.first_page == row.last_page for row in rows)
    return [(row.kind, row.state) for row in rows]


def test_a_container_is_read_over_passes_and_its_held_member_filled_in_place(
    wworld: CWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    x = wworld.x
    limits = property(lambda _s: replace(ExtractionLimits(), max_passages=2))
    monkeypatch.setattr(ExtractionSettings, "document_limits", limits)
    x.run(extended_formats=True)
    assert x.by_extractor()["zip"] == [("partial", "pages_pending")]
    status = x.service(extended_formats=True).status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 1)
    for _pass in range(3):
        x.world.clock.now += timedelta(minutes=30)
        x.run(extended_formats=True)
    # Everything but the member with no converter; its hold is one stored row.
    assert x.by_extractor()["zip"] == [("partial", "converter_unavailable")]
    before = {locator: body for locator, _method, body in x.passages("zip")}
    assert list(before.values()) == [
        "first member",
        "second",
        "fourth",
        "fifth member",
        "sixth member",
    ]
    held = [json.loads(state) for kind, state in _walk_rows(wworld) if kind == "container item"]
    assert [(item["at"], item["cause"]) for item in held] == [([2, 2, 1], "converter_unavailable")]
    status = x.service(extended_formats=True).status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (1, 1)

    def converts(argv: Any, *, seconds: float, home: Path) -> int:  # noqa: ANN401
        outdir = Path(argv[argv.index("--outdir") + 1])
        (outdir / "document.docx").write_bytes(docx(para("third, converted")))
        return 0

    reads: list[str] = []

    class WithOffice(NativeExtractors):
        def extract(self, path: Path, extractor_id: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
            reads.append(extractor_id)
            return super().extract(path, extractor_id, *args, **kw)

    x.wrap = lambda native: WithOffice(
        ocr=native._ocr, scratch=native._scratch, converter=office("/bin/sh", converts)
    )
    x.world.clock.now += timedelta(days=2)
    x.run(extended_formats=True)
    assert x.by_extractor()["zip"] == [("staged", None)]
    assert reads == ["zip", "doc"]  # the archive, and in it the held member alone
    after = [(locator, body) for locator, _method, body in x.passages("zip")]
    assert [body for _locator, body in after][2] == "third, converted"
    assert {locator: body for locator, body in after if locator in before} == before
    assert len(after) == len(before) + 1
    assert _walk_rows(wworld) == []


def test_a_member_without_its_password_reopens_the_job_on_a_new_password_set(
    wworld: CWorld, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    x = wworld.x
    secrets = tmp_path / "passwords.txt"
    secrets.write_text("first\n")
    secrets.chmod(0o600)
    x.password_file = secrets

    def converts(argv: Any, *, seconds: float, home: Path) -> int:  # noqa: ANN401
        outdir = Path(argv[argv.index("--outdir") + 1])
        (outdir / "document.docx").write_bytes(docx(para("third, decrypted")))
        return 0

    def decrypt(_path: Path, _kind: str, passwords: Any) -> Any:  # noqa: ANN401
        return b"plain" if "second" in passwords else encrypted.Refusal.NO_PASSWORD

    monkeypatch.setattr(encrypted, "decrypt_legacy", decrypt)
    x.wrap = lambda native: NativeExtractors(
        ocr=native._ocr,
        scratch=native._scratch,
        passwords=native._passwords,
        converter=office("/bin/sh", converts),
    )
    x.run(extended_formats=True)
    assert x.by_extractor()["zip"] == [("partial", "password_required")]
    before = {locator: body for locator, _method, body in x.passages("zip")}
    assert len(before) == 5
    x.world.clock.now += timedelta(days=40)
    x.run(extended_formats=True)
    assert x.by_extractor()["zip"] == [("partial", "password_required")]  # time opens nothing
    secrets.write_text("first\nsecond\n")
    x.run(extended_formats=True)
    assert x.by_extractor()["zip"] == [("staged", None)]
    after = [(locator, body) for locator, _method, body in x.passages("zip")]
    assert after[2][1] == "third, decrypted"
    assert {locator: body for locator, body in after if locator in before} == before
    assert _walk_rows(wworld) == []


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
