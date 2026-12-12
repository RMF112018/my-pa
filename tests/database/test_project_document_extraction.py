"""WP-PDI-10: durable native extraction against a live server (PDI-PLAT-21).

The `database` tier, on a disposable head-migrated clone: a real WP-PDI-1
admission of a synthetic INDEX (`mcp` workspace), a synthetic mirror in a second
files workspace (`work`) holding real synthetic documents (PDF, XLSX, DOCX, PNG,
an encrypted PDF, a drawing) with sync receipts, the real WP-PDI-9 mirror pass,
and the real extraction pass over both through `SqlProjectDocumentExtractionStore`.
Every name, id, eTag, path and byte is SYNTHETIC.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select, update

from my_pa.application import project_document_extraction as service_module
from my_pa.application.project_document_extraction import (
    ExtractionLockedError,
    ExtractionSettings,
    ProjectDocumentExtraction,
)
from my_pa.application.project_document_reads import ContentSearchRequest
from my_pa.bootstrap.project_document_extraction import (
    PDI_EXTRACTION_LOCK_KEY,
    extraction_sessions,
)
from my_pa.domain.project_documents import extraction as domain
from my_pa.domain.project_documents.extraction import ExtractionLimits, Extractor
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.tables import (
    project_document_content_passages,
    project_document_extraction_attempts,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_mirror_observations,
)
from tests.database.test_project_document_mirror import (
    MIRROR,
    SHARED_DIR,
    TEAM_DIR,
    World,
    _Clock,
    _put_receipt,
    _receipt,
    _snapshot,
    _write,
    g,
)
from tests.database.test_project_document_mirror import TEAM as TEAM_DRIVE
from tests.database.test_project_documents import PRINCIPAL, _CountingStore, _project, _service
from tests.pdi_publication_samples import Item, SyntheticProject
from tests.unit.test_project_document_extraction import (
    FakeOcr,
    docx,
    para,
    pdf_bytes,
    png,
    xlsx,
)

pytestmark = pytest.mark.database

REPORT: Final = pdf_bytes(["Synthetic sheet pile proposal page one", "Synthetic page two text"])
LOCKED: Final = pdf_bytes(["Synthetic locked page text body"], encrypt="pw")
SHEET: Final = xlsx('<row r="1"><c r="A1" t="inlineStr"><is><t>Synthetic bid</t></is></c></row>')
LETTER: Final = docx(para("Synthetic unbound letter paragraph"))
SCAN: Final = png(40, 20)
SHARED_PDF: Final = pdf_bytes(["Synthetic shared library document"])

TEAM_ITEMS: Final = (
    Item("R-1", "Team/A/report.pdf", g(21, 1)),
    Item("X-1", "Team/A/bid.xlsx", g(22, 1)),
    Item("L-1", "Team/B/letter.docx", g(23, 1)),
    Item("CP-1", "Team/B/copy.pdf", g(24, 1)),
    Item("IM-1", "Team/C/scan.png", g(25, 1)),
    Item("DW-1", "Team/C/plan.dwg", g(26, 1)),
    Item("EN-1", "Team/C/locked.pdf", g(27, 1)),
)
#: library-relative path -> (bytes, receipt eTag or None, receipt bytes).
TEAM: Final[dict[str, tuple[bytes | None, str | None, bytes | None]]] = {
    "A/report.pdf": (REPORT, g(21, 1), REPORT),
    "A/bid.xlsx": (SHEET, g(22, 1), SHEET),
    # No receipt row: an unbound (candidate) file, staged privately all the same.
    "B/letter.docx": (LETTER, None, None),
    # The same bytes as the report under another item: one job.
    "B/copy.pdf": (REPORT, g(24, 1), REPORT),
    "C/scan.png": (SCAN, g(25, 1), SCAN),
    "C/plan.dwg": (b"AC1032 synthetic drawing", g(26, 1), b"AC1032 synthetic drawing"),
    "C/locked.pdf": (LOCKED, g(27, 1), LOCKED),
}
SHARED: Final = {"S.pdf": (SHARED_PDF, g(12, 1), SHARED_PDF)}


@dataclass
class XWorld:
    world: World
    scratch: Path
    ocr: FakeOcr = field(default_factory=lambda: FakeOcr(available=False))
    settings: ExtractionSettings = field(default_factory=ExtractionSettings)

    @property
    def engine(self) -> Engine:
        return self.world.engine

    def service(self, **overrides: Any) -> ProjectDocumentExtraction:  # noqa: ANN401
        settings = ExtractionSettings(**{**_fields(self.settings), **overrides})
        return ProjectDocumentExtraction(
            stores=self.world.stores,
            sessions=extraction_sessions(self.engine),
            extractors=NativeExtractors(ocr=self.ocr, scratch=ProtectedScratch(self.scratch)),
            scratch=ProtectedScratch(self.scratch),
            settings=settings,
            clock=self.world.clock,
            lock=lambda: single_flight(self.engine, key=PDI_EXTRACTION_LOCK_KEY),
        )

    def run(self, **overrides: Any) -> dict[str, int]:  # noqa: ANN401
        self.world.clock.tick()
        return dict(self.service(**overrides).run(PRINCIPAL).counts)

    def jobs(self) -> dict[tuple[str, str], tuple[str, str | None, int]]:
        """`(sha prefix, extractor) -> (status, reason, passages)`."""
        with self.engine.connect() as connection:
            rows = connection.execute(select(project_document_extraction_jobs)).all()
        return {
            (row.sha256[:8], row.extractor_id): (row.status, row.reason, row.passages)
            for row in rows
        }

    def by_extractor(self) -> dict[str, list[tuple[str, str | None]]]:
        found: dict[str, list[tuple[str, str | None]]] = {}
        with self.engine.connect() as connection:
            for row in connection.execute(select(project_document_extraction_jobs)).all():
                found.setdefault(row.extractor_id, []).append((row.status, row.reason))
        return {key: sorted(value) for key, value in found.items()}

    def passages(self, extractor: str) -> list[tuple[str, str, str]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(project_document_extraction_passages)
                .where(project_document_extraction_passages.c.extractor_id == extractor)
                .order_by(
                    project_document_extraction_passages.c.sha256,
                    project_document_extraction_passages.c.ordinal,
                )
            ).all()
        return [(row.locator, row.extraction_method, row.text) for row in rows]


def _fields(settings: ExtractionSettings) -> dict[str, object]:
    return {name: getattr(settings, name) for name in ExtractionSettings.__dataclass_fields__}


@pytest.fixture
def xworld(migrated_engine: Engine, tmp_path: Path) -> Iterator[XWorld]:
    mcp = tmp_path / "mcp"
    work = tmp_path / "work"
    mcp.mkdir()
    work.mkdir()
    project = SyntheticProject(mcp, _project(migrated_engine))
    mcp_store = _CountingStore(FilesystemFileWorkspaceStore(mcp, disk_reserve_bytes=0))
    work_store = _CountingStore(FilesystemFileWorkspaceStore(work, disk_reserve_bytes=0))
    clock = _Clock()
    _write(work / MIRROR / TEAM_DIR, TEAM)
    _write(work / MIRROR / SHARED_DIR, SHARED)
    _put_receipt(work, "Team Lib", _receipt(TEAM))
    _put_receipt(work, "Nested Shared", _receipt(SHARED))
    admission = _service(migrated_engine, mcp_store, clock)  # type: ignore[arg-type]
    world = World(migrated_engine, project, work, mcp_store, work_store, clock, admission)
    world.register_pdi()
    world.admit(TEAM_ITEMS)
    world.register_mirrors()
    world.run()
    yield XWorld(world, tmp_path / "scratch")


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()[:8]


# --- one pass ---------------------------------------------------------------------------


def test_one_pass_stages_every_supported_file_once_and_reads_only(xworld: XWorld) -> None:
    before = _snapshot(xworld.world.work)
    opened = xworld.world.work_store.opens
    counts = xworld.run()
    jobs = xworld.jobs()
    assert jobs[(_sha(REPORT), "pdf")] == ("staged", None, 2)
    assert jobs[(_sha(SHEET), "xlsx")] == ("staged", None, 1)
    assert jobs[(_sha(LETTER), "docx")] == ("staged", None, 1)
    assert jobs[(_sha(SHARED_PDF), "pdf")] == ("staged", None, 1)
    assert jobs[(_sha(SCAN), "image")] == ("deferred", "ocr_engine_unavailable", 0)
    assert jobs[(_sha(LOCKED), "pdf")] == ("unsupported", "encrypted", 0)
    assert jobs[(_sha(b"AC1032 synthetic drawing"), "none")] == (
        "unsupported",
        "drawing_format",
        0,
    )
    # The report and its copy are the same bytes: one job, one read.
    assert len(jobs) == 7
    # Read: report, sheet, letter, shared, locked (the drawing and the image are never read).
    assert xworld.world.work_store.opens - opened == 5
    assert counts["job_staged"] == 4
    assert ("page 1", "pdf_text_layer", "Synthetic sheet pile proposal page one") in (
        xworld.passages("pdf")
    )
    assert xworld.passages("xlsx") == [
        ("'Bid Level'!A1:A1", "ooxml_spreadsheet_cached_values", "A1: Synthetic bid")
    ]
    # Read only, and nothing left in scratch.
    assert _snapshot(xworld.world.work) == before
    assert list(xworld.scratch.iterdir()) == []


def test_unchanged_bytes_are_never_extracted_again(xworld: XWorld) -> None:
    xworld.run()
    opened = xworld.world.work_store.opens
    counts = xworld.run()
    assert xworld.world.work_store.opens == opened
    assert not any(key.startswith("job_") for key in counts)


def test_a_move_or_a_new_etag_over_identical_bytes_reuses_the_extraction(xworld: XWorld) -> None:
    xworld.run()
    base = xworld.world.work / MIRROR / TEAM_DIR
    (base / "A/report.pdf").rename(base / "A/report-moved.pdf")
    xworld.world.run()  # the mirror re-observes and re-hashes: same SHA-256
    opened = xworld.world.work_store.opens
    counts = xworld.run()
    assert xworld.world.work_store.opens == opened
    assert not any(key.startswith("job_") for key in counts)
    assert xworld.jobs()[(_sha(REPORT), "pdf")] == ("staged", None, 2)


def test_a_profile_bump_requeues_only_that_extractor(
    xworld: XWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    xworld.run()
    bumped = Extractor("xlsx", "pdi-xlsx-v2", "ooxml_spreadsheet_cached_values")
    monkeypatch.setitem(domain.EXTRACTORS, "xlsx", bumped)  # type: ignore[index]
    monkeypatch.setattr(
        service_module,
        "CURRENT_PROFILES",
        tuple((e.extractor_id, e.version) for e in domain.EXTRACTORS.values()),
    )
    counts = xworld.run()
    assert counts["enqueued_eligible"] == 1
    assert counts["job_staged"] == 1
    with xworld.engine.connect() as connection:
        versions = connection.execute(
            select(project_document_extraction_jobs.c.extractor_version).where(
                project_document_extraction_jobs.c.extractor_id == "xlsx"
            )
        ).scalars()
        assert sorted(versions) == ["pdi-xlsx-v1", "pdi-xlsx-v2"]


def test_bytes_that_change_while_read_are_deferred_and_never_staged(xworld: XWorld) -> None:
    target = xworld.world.work / MIRROR / TEAM_DIR / "A/bid.xlsx"
    inner = xworld.world.work_store.inner

    class Racing(_CountingStore):
        def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
            reader = inner.open_download(path, **kwargs)
            if path.endswith("A/bid.xlsx"):
                with target.open("ab") as handle:
                    handle.write(b"still copying")
            return reader

    xworld.world.work_store = Racing(inner)
    xworld.run()
    assert xworld.jobs()[(_sha(SHEET), "xlsx")] == ("deferred", "bytes_changed", 0)
    assert xworld.passages("xlsx") == []
    assert list(xworld.scratch.iterdir()) == []


def test_a_file_touched_after_its_last_chunk_is_deferred(xworld: XWorld) -> None:
    # Same size, same bytes, but the version moves once the read is over: only the
    # re-stat after the copy can tell, so the copy is not trusted to be the observation.
    target = xworld.world.work / MIRROR / TEAM_DIR / "B/letter.docx"
    inner = xworld.world.work_store.inner

    class Reader:
        def __init__(self, wrapped: Any) -> None:  # noqa: ANN401
            self.wrapped = wrapped

        def read_range(self, start: int, length: int) -> Iterator[bytes]:
            yield from self.wrapped.read_range(start, length)
            stat = target.stat()
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))

        def close(self) -> None:
            self.wrapped.close()

    class Touching(_CountingStore):
        def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
            reader = inner.open_download(path, **kwargs)
            return Reader(reader) if path.endswith("B/letter.docx") else reader

    xworld.world.work_store = Touching(inner)
    xworld.run()
    assert xworld.by_extractor()["docx"] == [("deferred", "bytes_changed")]
    assert xworld.passages("docx") == []


def test_bytes_that_do_not_hash_to_the_observation_are_deferred(xworld: XWorld) -> None:
    # Same size, other bytes, the observation's version kept: only the digest can tell.
    target = xworld.world.work / MIRROR / TEAM_DIR / "B/letter.docx"
    with xworld.engine.begin() as connection:
        connection.execute(
            update(project_document_mirror_observations)
            .where(project_document_mirror_observations.c.path.endswith("B/letter.docx"))
            .values(sha256="f" * 64)
        )
    assert target.exists()
    xworld.run()
    statuses = xworld.by_extractor()["docx"]
    assert statuses == [("deferred", "bytes_changed")]
    assert xworld.passages("docx") == []


def test_verified_bindings_are_picked_before_unbound_staging(xworld: XWorld) -> None:
    report = xworld.service().run(PRINCIPAL, dry_run=True)
    priorities = [entry["priority"] for entry in report.plan]
    assert priorities.index("unbound_staging") > priorities.index("verified")
    assert priorities[-1] == "unbound_staging"
    # A dry run writes nothing and reads no file.
    with xworld.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_extraction_jobs)
            ).scalar_one()
            == 0
        )
    assert report.budgets["max_files"] == 50
    assert report.budgets["ocr_engine"] == "unavailable"


def test_the_file_budget_bounds_a_pass_and_the_rest_waits(xworld: XWorld) -> None:
    counts = xworld.run(max_files=1)
    assert counts["job_staged"] == 1
    statuses = [status for status, _reason, _n in xworld.jobs().values()]
    assert statuses.count("staged") == 1
    assert "queued" not in statuses and "extracting" not in statuses
    xworld.run()
    assert [s for s, _r, _n in xworld.jobs().values()].count("staged") == 4


def test_a_page_budget_too_small_for_a_document_leaves_it_for_a_later_pass(
    xworld: XWorld,
) -> None:
    counts = xworld.run(
        max_pages=2, limits=ExtractionLimits(max_document_pages=2, max_document_ocr_pages=0)
    )
    # One PDF uses the pass's pages; the other fits a later pass and waits, unrecorded.
    assert counts["deferred_page_budget"] == 1
    jobs = xworld.jobs()
    pair = {jobs[(_sha(SHARED_PDF), "pdf")][0], jobs[(_sha(REPORT), "pdf")][0]}
    assert pair == {"staged", "eligible"}
    xworld.run(max_pages=2, limits=ExtractionLimits(max_document_pages=2))
    jobs = xworld.jobs()
    assert jobs[(_sha(SHARED_PDF), "pdf")][0] == jobs[(_sha(REPORT), "pdf")][0] == "staged"


def test_an_ocr_engine_installed_later_picks_up_the_deferred_image(xworld: XWorld) -> None:
    xworld.run()
    assert xworld.jobs()[(_sha(SCAN), "image")][0] == "deferred"
    xworld.ocr = FakeOcr()
    xworld.run()
    assert xworld.jobs()[(_sha(SCAN), "image")] == ("staged", None, 1)
    assert xworld.passages("image") == [("image", "ocr_tesseract", "SCANNED SYNTHETIC TEXT")]


def test_a_crashed_extraction_is_recovered_and_retries_are_bounded(xworld: XWorld) -> None:
    xworld.run()
    key = project_document_extraction_jobs.c.extractor_id == "xlsx"
    for attempt in range(1, domain.MAX_FAILURES + 1):
        with xworld.engine.begin() as connection:
            connection.execute(
                update(project_document_extraction_jobs)
                .where(key)
                .values(
                    status="extracting",
                    lease_until=xworld.world.clock.now - timedelta(seconds=1),
                )
            )
        counts = xworld.run(max_files=1)
        assert sum(v for k, v in counts.items() if k.startswith("lease_")) == 1
        status, reason, _ = xworld.jobs()[(_sha(SHEET), "xlsx")]
        if attempt < domain.MAX_FAILURES:
            assert (status, reason) == ("deferred", "lease_expired")
        else:
            assert (status, reason) == ("failed", "retries_exhausted")
    with xworld.engine.connect() as connection:
        reasons = connection.execute(
            select(project_document_extraction_attempts.c.reason).where(
                project_document_extraction_attempts.c.extractor_id == "xlsx"
            )
        ).scalars()
        assert sorted(r or "" for r in reasons).count("lease_expired") == domain.MAX_FAILURES - 1


def test_an_operator_pass_refuses_while_the_step_holds_the_lock(xworld: XWorld) -> None:
    with single_flight(xworld.engine, key=PDI_EXTRACTION_LOCK_KEY) as held:
        assert held
        with pytest.raises(ExtractionLockedError):
            xworld.service().run_exclusive(PRINCIPAL)


def test_the_scheduled_pass_runs_under_the_lock_the_scheduler_holds(xworld: XWorld) -> None:
    # The cycle scheduler takes the step's lock on its own connection, then runs the
    # step: the pass must not try to take it again (it would refuse every interval).
    with single_flight(xworld.engine, key=PDI_EXTRACTION_LOCK_KEY) as held:
        assert held
        counts = dict(xworld.service().run(PRINCIPAL).counts)
    assert counts["job_staged"] == 4


def test_a_disabled_root_is_not_extracted(xworld: XWorld) -> None:
    xworld.world.mirrors().set_enabled(
        PRINCIPAL, xworld.world.project_id, TEAM_DRIVE, enabled=False
    )
    xworld.run()
    extracted = {key for key, (status, _r, _n) in xworld.jobs().items() if status == "staged"}
    assert extracted == {(_sha(SHARED_PDF), "pdf")}


def test_status_counts_files_by_job_status_per_library(xworld: XWorld) -> None:
    xworld.run()
    status = xworld.service().status(PRINCIPAL)
    by_status = status["by_status"]
    assert by_status == {"deferred": 1, "staged": 5, "unsupported": 2}
    libraries = status["libraries"]
    assert isinstance(libraries, list) and len(libraries) == 2
    team = next(entry for entry in libraries if entry["files"] == 7)
    assert team["by_status"] == {"deferred": 1, "staged": 4, "unsupported": 2}
    assert team["awaiting_stable_hash"] == 0


def test_staged_passages_are_never_current_content(xworld: XWorld) -> None:
    xworld.run()
    with xworld.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_content_passages)
            ).scalar_one()
            == 0
        )
    request = ContentSearchRequest.build(project_id=xworld.world.project_id, query="sheet pile")
    result = xworld.world.read("content_search", request)
    rendered = str(result)
    assert "Synthetic sheet pile proposal" not in rendered


def test_every_extraction_row_is_partitioned_by_principal(xworld: XWorld) -> None:
    xworld.run()
    with xworld.engine.connect() as connection:
        for table in (
            project_document_extraction_jobs,
            project_document_extraction_attempts,
            project_document_extraction_passages,
        ):
            owners = set(connection.execute(select(table.c.principal_id).distinct()).scalars())
            assert owners == {PRINCIPAL}
