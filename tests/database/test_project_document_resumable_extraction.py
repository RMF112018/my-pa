"""WP-PDI-20: resumable page-range extraction against a live server.

The `database` tier, on a disposable head-migrated clone, through the real
`SqlProjectDocumentExtractionStore`: the WP-PDI-10 synthetic mirror world with
its report replaced by a SYNTHETIC scanned PDF (no text layer; every page has
its own width, so the fake OCR engine knows which page it saw). A fake
monotonic clock only OCR advances, so a pass's deadline allows exactly three
pages. Checkpoints are persisted per window, resumed from, invalidated by a new
local version and pruned when no observation names their bytes.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import replace as dc_replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest
from sqlalchemy import Engine, select, update

from my_pa.application import project_document_extraction as service_module
from my_pa.application.project_document_extraction import (
    ExtractionSettings,
    ProjectDocumentExtraction,
)
from my_pa.bootstrap.project_document_extraction import extraction_sessions
from my_pa.domain.project_documents.extraction import (
    LEASE_SUSPECTED,
    MAX_FAILURES,
    PAGE_PENDING_METHOD,
    ExtractionLimits,
    ExtractionResult,
    JobOutcome,
    JobStatus,
    OcrPage,
    PageProgress,
    Tile,
    Unit,
    backoff,
    checkpoint_profile,
    pending_of,
    progress_checkpoint,
    resumable_counts,
    split_progress,
    stage,
)
from my_pa.infrastructure.document_extraction import pdf as pdf_module
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_document_content_writer import (
    SqlProjectDocumentContentWriterStore,
)
from my_pa.infrastructure.persistence.project_document_extraction import (
    SqlProjectDocumentExtractionStore,
)
from my_pa.infrastructure.persistence.tables import (
    project_document_extraction_checkpoints,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_mirror_observations,
)
from tests.database.test_project_document_extraction import SHARED, TEAM, TEAM_ITEMS
from tests.database.test_project_document_mirror import (
    MIRROR,
    SHARED_DIR,
    TEAM_DIR,
    World,
    _Clock,
    _put_receipt,
    _receipt,
    _write,
    g,
)
from tests.database.test_project_documents import PRINCIPAL, _CountingStore, _project, _service
from tests.pdi_publication_samples import SyntheticProject
from tests.unit.test_project_document_resumable_extraction import (
    WIDTHS,
    FakeMonotonic,
    PageOcr,
    scanned_pdf,
)

pytestmark = pytest.mark.database

SCANNED: Final = scanned_pdf(WIDTHS)
THREE_PAGES: Final = {"max_seconds": 2.5, "checkpoint_pages": 2}
jobs = project_document_extraction_jobs
checkpoints = project_document_extraction_checkpoints
passages = project_document_extraction_passages


@dataclass
class RWorld:
    world: World
    scratch: ProtectedScratch
    clock: FakeMonotonic
    ocr: PageOcr

    @property
    def engine(self) -> Engine:
        return self.world.engine

    def run(self, **overrides: Any) -> dict[str, int]:  # noqa: ANN401
        self.world.clock.tick()
        service = ProjectDocumentExtraction(
            stores=self.world.stores,
            sessions=extraction_sessions(self.engine),
            extractors=NativeExtractors(ocr=self.ocr, scratch=self.scratch),
            scratch=self.scratch,
            settings=ExtractionSettings(**{**THREE_PAGES, **overrides}),
            clock=self.world.clock,
        )
        return dict(service.run(PRINCIPAL).counts)

    def job(self) -> Any:  # noqa: ANN401
        with self.engine.connect() as connection:
            return connection.execute(
                select(jobs).where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            ).one()

    def ranges(self) -> list[tuple[int, int]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(checkpoints.c.first_page, checkpoints.c.last_page).order_by(
                    checkpoints.c.first_page
                )
            ).all()
        return [(row.first_page, row.last_page) for row in rows]

    def ranges_of(self, extractors: list[str]) -> list[tuple[int, int]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(checkpoints.c.first_page, checkpoints.c.last_page).where(
                    checkpoints.c.extractor_id.in_(extractors)
                )
            ).all()
        return [(row.first_page, row.last_page) for row in rows]

    def widths(self) -> list[int]:
        return [size[0] for size in self.ocr.calls]


@pytest.fixture
def rworld(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[RWorld]:
    team: dict[str, tuple[bytes | None, str | None, bytes | None]] = {
        **TEAM,
        "A/report.pdf": (SCANNED, g(21, 1), SCANNED),
        "B/copy.pdf": (SCANNED, g(24, 1), SCANNED),
    }
    yield _rworld(migrated_engine, tmp_path, monkeypatch, team)


def _rworld(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    team: dict[str, tuple[bytes | None, str | None, bytes | None]],
) -> RWorld:
    mcp = tmp_path / "mcp"
    work = tmp_path / "work"
    mcp.mkdir()
    work.mkdir()
    project = SyntheticProject(mcp, _project(migrated_engine))
    mcp_store = _CountingStore(FilesystemFileWorkspaceStore(mcp, disk_reserve_bytes=0))
    work_store = _CountingStore(FilesystemFileWorkspaceStore(work, disk_reserve_bytes=0))
    clock = _Clock()
    _write(work / MIRROR / TEAM_DIR, team)
    _write(work / MIRROR / SHARED_DIR, SHARED)
    _put_receipt(work, "Team Lib", _receipt(team))
    _put_receipt(work, "Nested Shared", _receipt(SHARED))
    admission = _service(migrated_engine, mcp_store, clock)  # type: ignore[arg-type]
    world = World(migrated_engine, project, work, mcp_store, work_store, clock, admission)
    world.register_pdi()
    world.admit(TEAM_ITEMS)
    world.register_mirrors()
    world.run()
    fake = FakeMonotonic()
    namespace = SimpleNamespace(monotonic=fake.monotonic)
    monkeypatch.setattr(service_module, "time", namespace)
    monkeypatch.setattr(pdf_module, "time", namespace)
    ocr = PageOcr(fake)
    return RWorld(world, ProtectedScratch(tmp_path / "scratch"), fake, ocr)


def test_passes_resume_from_persisted_checkpoints_and_complete(rworld: RWorld) -> None:
    rworld.run()
    first = rworld.job()
    assert (first.status, first.reason, list(first.gaps)) == (
        "partial",
        "pages_pending",
        ["pages 4-7: pending"],
    )
    assert first.inspected_units == 3 and first.passages == 3
    assert rworld.ranges() == [(1, 2), (3, 3)]
    rworld.run()
    second = rworld.job()
    assert second.inspected_units == 6 and list(second.gaps) == ["pages 7: pending"]
    assert rworld.ranges() == [(1, 2), (3, 3), (4, 5), (6, 6)]
    rworld.run()
    done = rworld.job()
    assert (done.status, done.coverage, done.inspected_units) == (
        "staged",
        "complete_for_profile",
        7,
    )
    assert rworld.ranges() == []
    with rworld.engine.connect() as connection:
        locators = connection.execute(
            select(project_document_extraction_passages.c.locator)
            .where(project_document_extraction_passages.c.sha256 == done.sha256)
            .order_by(project_document_extraction_passages.c.ordinal)
        ).scalars()
        assert list(locators) == [f"page {n}" for n in range(1, 8)]
    assert len(rworld.widths()) == len(set(rworld.widths())) == 7


def test_a_crashed_pass_resumes_after_its_last_checkpoint(rworld: RWorld) -> None:
    rworld.run()
    assert rworld.ranges() == [(1, 2), (3, 3)]
    # The worker dies mid-document: the job is left `extracting` with its lease.
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(
                status="extracting",
                claimed_from="partial",
                lease_until=rworld.world.clock.now - timedelta(seconds=1),
            )
        )
    counts = rworld.run()
    assert counts.get("lease_lease_expired") == 1
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(next_attempt_at=rworld.world.clock.now)
        )
    rworld.run()
    assert rworld.job().inspected_units == 6
    assert len(rworld.widths()) == len(set(rworld.widths())) == 6


def test_a_new_version_invalidates_and_new_bytes_prune_checkpoints(rworld: RWorld) -> None:
    rworld.run()
    assert rworld.ranges() == [(1, 2), (3, 3)]
    # The checkpoints were read from another local version (a new source eTag).
    with rworld.engine.begin() as connection:
        connection.execute(update(checkpoints).values(source_version="fv1_" + "9" * 64))
    counts = rworld.run()
    assert counts.get("checkpoints_invalidated") == 1
    assert rworld.ranges() == [(1, 2), (3, 3)]
    assert rworld.job().inspected_units == 3  # never fewer for the same bytes
    assert rworld.widths().count(rworld.widths()[0]) == 2
    # No observation names these bytes any more: the checkpoints are pruned.
    with rworld.engine.begin() as connection:
        connection.execute(
            update(project_document_mirror_observations)
            .where(project_document_mirror_observations.c.sha256 == rworld.job().sha256)
            .values(sha256="e" * 64)
        )
    counts = rworld.run()
    assert counts.get("checkpoints_pruned") == 2
    assert rworld.ranges() == []


def test_a_window_paced_mid_way_checkpoints_and_stages_its_settled_pages(
    rworld: RWorld,
) -> None:
    """Two passages a pass, four-page windows (WP-PDI-20e): pages 3-7 are pending.

    The checkpoint's OCR pages stay within its range (the table's CHECK); what is
    read is staged at once and the rest is read by the next passes, never cut.
    """
    paced: dict[str, Any] = {
        "max_seconds": 100.0,
        "checkpoint_pages": 4,
        "limits": dc_replace(ExtractionLimits(), max_passages=2),
    }
    counts = rworld.run(**paced)
    assert counts.get("extractor_raised") is None, counts
    assert counts["pages_pending_paced"] >= 5
    job = rworld.job()
    assert (job.status, job.reason, job.failures) == ("partial", "pages_pending", 0)
    assert (job.passages, job.inspected_units) == (2, 2)
    assert list(job.gaps) == ["pages 3-7: pending"]
    assert (1, 2) in rworld.ranges()
    for _ in range(6):
        if rworld.job().status == "staged":
            break
        rworld.world.clock.now = rworld.job().next_attempt_at
        rworld.run(**paced)
    job = rworld.job()
    assert (job.status, job.passages, list(job.gaps)) == ("staged", 7, [])


def test_a_document_of_units_resumes_from_its_stored_unit_checkpoint(
    rworld: RWorld,
) -> None:
    """WP-PDI-20e: a `docx` checkpoint by unit ordinals is resumed past, then dropped.

    The letter's one unit is stored as a checkpoint (ordinals 1-1) holding a
    marker text; the next pass skips ordinal 1 (already read) and stages the
    checkpoint's unit, so the staged text is the checkpoint's, then settles.
    """
    rworld.run(max_seconds=100.0)
    with rworld.engine.begin() as connection:
        job = connection.execute(select(jobs).where(jobs.c.extractor_id == "docx")).one()
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "docx")
            .values(
                status="partial",
                reason="pages_pending",
                next_attempt_at=rworld.world.clock.now,
            )
        )
        connection.execute(
            checkpoints.insert().values(
                principal_id=job.principal_id,
                project_id=job.project_id,
                sha256=job.sha256,
                extractor_id="docx",
                extractor_version=job.extractor_version,
                first_page=1,
                last_page=1,
                total_pages=1,
                source_drive_id=job.source_drive_id,
                source_path=job.source_path,
                source_version=job.source_version,
                profile=checkpoint_profile(ExtractionLimits(), "docx"),
                units=[["paragraph 1", "SYNTHETIC CHECKPOINTED UNIT", "docx_paragraphs", None]],
                inspected=1,
                ocr_pages=0,
                gaps=[],
                truncated=False,
                created_at=rworld.world.clock.now,
            )
        )
    assert rworld.ranges_of(["docx"]) == [(1, 1)]
    rworld.run(max_seconds=100.0)
    with rworld.engine.connect() as connection:
        after = connection.execute(select(jobs).where(jobs.c.extractor_id == "docx")).one()
        texts = (
            connection.execute(select(passages.c.text).where(passages.c.extractor_id == "docx"))
            .scalars()
            .all()
        )
    assert (after.status, list(after.gaps)) == ("staged", [])
    assert texts == ["SYNTHETIC CHECKPOINTED UNIT"]
    assert rworld.ranges_of(["docx"]) == []  # settled: checkpoints dropped


def test_only_the_attempt_holding_the_lease_writes_a_checkpoint(rworld: RWorld) -> None:
    rworld.run()
    held = rworld.world.clock.now + timedelta(hours=2)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(status="extracting", claimed_from="partial", lease_until=held)
        )
    job = rworld.job()
    key = (job.project_id, job.sha256, job.extractor_id, job.extractor_version)
    sessions = extraction_sessions(rworld.engine)
    with sessions() as store:
        source, checkpoint = store.checkpoints(PRINCIPAL, key)[-1]
    late = dc_replace(checkpoint, first_page=4, last_page=4, inspected=1, ocr_pages=1, units=())
    now = rworld.world.clock.now
    with sessions() as store:
        stale = store.save_checkpoint(
            PRINCIPAL, key, source, late, now, lease_until=held - timedelta(hours=1)
        )
    assert not stale
    assert rworld.ranges() == [(1, 2), (3, 3)]
    with sessions() as store:
        assert store.save_checkpoint(PRINCIPAL, key, source, late, now, lease_until=held)
    assert rworld.ranges() == [(1, 2), (3, 3), (4, 4)]


def test_both_statuses_count_documents_mid_resume_and_legacy_partials(rworld: RWorld) -> None:
    """WP-PDI-20b: a job holding checkpoints counts whatever its status, and so does a
    `partial` job with a legacy-resumable reason; a settled partial does not."""
    rworld.run()
    assert rworld.ranges() == [(1, 2), (3, 3)]
    resumed = rworld.job()
    with rworld.engine.begin() as connection:
        # Production 2026-12-16: mid-resume jobs are `extracting`, gaps not yet pending.
        connection.execute(
            update(jobs)
            .where(jobs.c.sha256 == resumed.sha256)
            .values(
                status="extracting",
                reason=None,
                gaps=[],
                claimed_from="partial",
                lease_until=rworld.world.clock.now + timedelta(hours=1),
            )
        )
        others = connection.execute(
            select(jobs.c.sha256)
            .where(jobs.c.sha256 != resumed.sha256)
            .order_by(jobs.c.sha256)
            .limit(3)
        ).scalars()
        for sha, (reason, gaps) in zip(
            list(others),
            [
                ("page_too_large", ["pages 1: page_too_large"]),
                ("pass_deadline", ["pages 4-9: pass_deadline"]),
                ("ocr_region_failed", ["pages 2: ocr_region_failed"]),
            ],
            strict=True,
        ):
            connection.execute(
                update(jobs)
                .where(jobs.c.sha256 == sha)
                .values(
                    status="partial",
                    reason=reason,
                    gaps=gaps,
                    coverage="partial",
                    staged_at=rworld.world.clock.now,
                )
            )
    service = ProjectDocumentExtraction(
        stores=rworld.world.stores,
        sessions=extraction_sessions(rworld.engine),
        extractors=NativeExtractors(ocr=rworld.ocr, scratch=rworld.scratch),
        scratch=rworld.scratch,
        settings=ExtractionSettings(**THREE_PAGES),
        clock=rworld.world.clock,
    )
    status = service.status(PRINCIPAL)
    assert (status["resumable_documents"], status["pending_pages"]) == (3, 4 + 1 + 6)
    project = resumed.project_id
    assert service.status(PRINCIPAL, "prj_" + "0" * 26)["resumable_documents"] == 0
    with rworld.engine.connect() as connection:
        writer = SqlProjectDocumentContentWriterStore(connection)
        assert resumable_counts(writer.resumable_documents(PRINCIPAL, project)) == {
            "resumable_documents": 3,
            "pending_pages": 11,
            "held_memory_pages": 0,
        }


def test_a_legacy_image_unrenderable_partial_counts_and_its_successor_does_not(
    rworld: RWorld,
) -> None:
    """WP-PDI-20c: `image_unrenderable` is legacy-resumable in SQL too (due once, counted
    as pending); `image_undecodable`, which replaced it, is settled and not counted."""
    rworld.run()
    documents, pages = _status(rworld)
    with rworld.engine.begin() as connection:
        # Two settled (`staged`) jobs, neither counted yet, recorded as image gaps.
        two = list(
            connection.execute(
                select(jobs.c.sha256)
                .where(jobs.c.status == "staged")
                .order_by(jobs.c.sha256)
                .limit(2)
            ).scalars()
        )
        for sha, code in zip(two, ["image_unrenderable", "image_undecodable"], strict=True):
            connection.execute(
                update(jobs)
                .where(jobs.c.sha256 == sha)
                .values(
                    status="partial",
                    reason=code,
                    gaps=[f"pages 1: {code}"],
                    coverage="partial",
                    staged_at=rworld.world.clock.now,
                )
            )
    assert _status(rworld) == (documents + 1, pages + 1)


def test_a_legacy_ocr_failed_partial_counts_and_its_successors_do_not(rworld: RWorld) -> None:
    """WP-PDI-20d: `ocr_failed` is legacy-resumable in SQL too; `ocr_region_failed`, which
    replaced it, is settled and not counted (as is `page_render_failed`, unit-tested)."""
    rworld.run()
    documents, pages = _status(rworld)
    with rworld.engine.begin() as connection:
        two = list(
            connection.execute(
                select(jobs.c.sha256)
                .where(jobs.c.status == "staged")
                .order_by(jobs.c.sha256)
                .limit(2)
            ).scalars()
        )
        for sha, code in zip(two, ["ocr_failed", "ocr_region_failed"], strict=True):
            connection.execute(
                update(jobs)
                .where(jobs.c.sha256 == sha)
                .values(
                    status="partial",
                    reason=code,
                    gaps=[f"pages 1: {code}"],
                    coverage="partial",
                    staged_at=rworld.world.clock.now,
                )
            )
    assert _status(rworld) == (documents + 1, pages + 1)


def _status(rworld: RWorld) -> tuple[int, int]:
    service = ProjectDocumentExtraction(
        stores=rworld.world.stores,
        sessions=extraction_sessions(rworld.engine),
        extractors=NativeExtractors(ocr=rworld.ocr, scratch=rworld.scratch),
        scratch=rworld.scratch,
        settings=ExtractionSettings(**THREE_PAGES),
        clock=rworld.world.clock,
    )
    status = service.status(PRINCIPAL)
    return int(str(status["resumable_documents"])), int(str(status["pending_pages"]))


def test_a_failed_or_unsupported_job_drops_its_checkpoints_and_is_not_resumable(
    rworld: RWorld,
) -> None:
    """WP-PDI-20b review: terminal jobs are never counted resumable, and hold no checkpoints."""
    rworld.run()
    assert rworld.ranges() == [(1, 2), (3, 3)]
    assert _status(rworld) == (1, 4)
    job = rworld.job()
    key = (job.project_id, job.sha256, job.extractor_id, job.extractor_version)
    # Checkpoints left behind by an older release under a terminal job: not counted.
    with rworld.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.sha256 == job.sha256).values(status="failed"))
    assert _status(rworld) == (0, 0)
    # The store drops them when a job ends `unsupported` (or `failed`).
    with rworld.engine.begin() as connection:
        connection.execute(update(jobs).where(jobs.c.sha256 == job.sha256).values(status="partial"))
    now = rworld.world.clock.now
    outcome = JobOutcome(
        JobStatus.UNSUPPORTED,
        "unsupported_encryption",
        None,
        False,
        None,
        None,
        0,
        None,
        now,
        now,
        0,
    )
    with extraction_sessions(rworld.engine)() as store:
        store.finish(PRINCIPAL, key, None, outcome)
    assert rworld.ranges() == []
    assert _status(rworld) == (0, 0)


def test_a_lease_that_ran_out_is_never_counted_and_keeps_its_checkpoints(
    rworld: RWorld,
) -> None:
    """WP-PDI-20d corrective 2: a restart is infrastructure, however often it recurs."""
    rworld.run()
    assert rworld.ranges() == [(1, 2), (3, 3)]
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(
                status="extracting",
                claimed_from="partial",
                attempts=MAX_FAILURES - 1,
                failures=MAX_FAILURES - 1,
                lease_until=rworld.world.clock.now - timedelta(seconds=1),
            )
        )
    with extraction_sessions(rworld.engine)() as store:
        recovered = store.recover_leases(PRINCIPAL, rworld.world.clock.now)
    assert recovered.get("lease_lease_expired") == 1
    assert not recovered.get("lease_retries_exhausted")
    job = rworld.job()
    assert (job.status, job.reason, job.failures) == ("deferred", "lease_expired", MAX_FAILURES - 1)
    assert job.next_attempt_at is not None
    assert rworld.ranges() == [(1, 2), (3, 3)]


def _expire(rworld: RWorld) -> Any:  # noqa: ANN401
    """Claim the 7-page job and let its lease run out; the store recovers it."""
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(
                status="extracting",
                claimed_from="partial",
                lease_until=rworld.world.clock.now - timedelta(seconds=1),
            )
        )
    with extraction_sessions(rworld.engine)() as store:
        recovered = store.recover_leases(PRINCIPAL, rworld.world.clock.now)
    return recovered, rworld.job()


def test_lease_expiries_in_a_row_back_off_to_a_day_and_never_fail(rworld: RWorld) -> None:
    """WP-PDI-20d corrective 3: a document that kills the pass process is not retried
    every pass: its expiries in a row back it off (capped at 24 h); it stays
    deferred with its checkpoints."""
    rworld.run()
    now = rworld.world.clock.now
    for expiries in range(1, 10):
        recovered, job = _expire(rworld)
        assert (job.status, job.failures, job.lease_expiries) == ("deferred", 0, expiries)
        assert job.next_attempt_at == backoff(expiries, now)
        assert bool(recovered.get("lease_expired_suspected")) is (expiries >= LEASE_SUSPECTED)
    assert job.next_attempt_at == now + timedelta(hours=24)
    assert rworld.ranges() == [(1, 2), (3, 3)]


def test_only_a_finish_resets_the_lease_expiries(rworld: RWorld) -> None:
    """Corrective 4: a document that saves progress and then kills the pass is still counted."""
    rworld.run()
    _expire(rworld)
    _recovered, job = _expire(rworld)
    assert job.lease_expiries == 2
    key, source, held = _claimed(rworld, failures=1)
    with extraction_sessions(rworld.engine)() as store:
        stored = store.checkpoints(PRINCIPAL, key)[-1][1]
        assert store.save_checkpoint(
            PRINCIPAL, key, source, stored, rworld.world.clock.now, lease_until=held
        )
    job = rworld.job()
    assert (job.failures, job.lease_expiries) == (0, 2)  # progress resets failures only
    _expire(rworld)
    assert rworld.job().lease_expiries == 3
    key, _source, _held = _claimed(rworld)
    now = rworld.world.clock.now
    outcome = JobOutcome(
        JobStatus.DEFERRED, "page_budget", now, False, None, None, 0, None, now, now, 0
    )
    with extraction_sessions(rworld.engine)() as store:
        store.finish(PRINCIPAL, key, None, outcome)  # a finish with no progress saved
    assert rworld.job().lease_expiries == 0


def test_a_job_that_runs_out_of_retries_keeps_its_checkpoints(rworld: RWorld) -> None:
    """WP-PDI-20d corrective 2: settled pages are never dropped for a failure."""
    rworld.run()
    key, _source, _held = _claimed(rworld, attempts=MAX_FAILURES, failures=MAX_FAILURES - 1)
    now = rworld.world.clock.now
    outcome = JobOutcome(
        JobStatus.DEFERRED, "extractor_error", now, True, None, None, 0, None, now, now, 0
    )
    with extraction_sessions(rworld.engine)() as store:
        store.finish(PRINCIPAL, key, None, outcome)
    job = rworld.job()
    assert (job.status, job.reason) == ("failed", "retries_exhausted")
    assert rworld.ranges() == [(1, 2), (3, 3)]


def _claimed(rworld: RWorld, **values: Any) -> tuple[Any, Any, Any]:  # noqa: ANN401
    held = rworld.world.clock.now + timedelta(hours=2)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(status="extracting", claimed_from="partial", lease_until=held, **values)
        )
    job = rworld.job()
    key = (job.project_id, job.sha256, job.extractor_id, job.extractor_version)
    with extraction_sessions(rworld.engine)() as store:
        source, _checkpoint = store.checkpoints(PRINCIPAL, key)[-1]
    return key, source, held


@pytest.mark.parametrize("progressed", [True, False])
def test_a_saved_checkpoint_resets_the_failures_only_when_it_progressed(
    rworld: RWorld, progressed: bool
) -> None:
    rworld.run()
    key, source, held = _claimed(rworld, attempts=MAX_FAILURES, failures=MAX_FAILURES - 1)
    with extraction_sessions(rworld.engine)() as store:
        assert store.save_checkpoint(
            PRINCIPAL,
            key,
            source,
            progress_checkpoint(PageProgress(page=4, held="work_stalled", idle=1), 7),
            rworld.world.clock.now,
            lease_until=held,
            progressed=progressed,
        )
    assert rworld.job().failures == (0 if progressed else MAX_FAILURES - 1)


def test_a_held_page_is_stepped_over_by_the_pending_count(rworld: RWorld) -> None:
    """Pages settled after a held page count as settled; the held page stays pending."""
    rworld.run()
    assert _status(rworld) == (1, 4)
    key, source, held = _claimed(rworld)
    with extraction_sessions(rworld.engine)() as store:
        for checkpoint in (
            progress_checkpoint(PageProgress(page=4, held="page_crashed", crashes=1), 7),
            dc_replace(store.checkpoints(PRINCIPAL, key)[-1][1], first_page=5, last_page=6),
        ):
            assert store.save_checkpoint(
                PRINCIPAL, key, source, checkpoint, rworld.world.clock.now, lease_until=held
            )
    with extraction_sessions(rworld.engine)() as store:
        _settled, partial = split_progress(c for _s, c in store.checkpoints(PRINCIPAL, key))
    assert partial[4].held == "page_crashed" and partial[4].crashes == 1
    job = rworld.job()
    with rworld.engine.connect() as connection:
        writer = SqlProjectDocumentContentWriterStore(connection)
        (document,) = writer.resumable_documents(PRINCIPAL, job.project_id)
    assert document.held == (4,)
    assert pending_of(document) == 2  # page 4 (held) and page 7


def test_a_page_held_for_memory_is_counted_apart(rworld: RWorld) -> None:
    """WP-PDI-20d corrective 4: SQL tells a page held for memory from other holds."""
    rworld.run()
    key, source, held = _claimed(rworld)
    with extraction_sessions(rworld.engine)() as store:
        for checkpoint in (
            progress_checkpoint(PageProgress(page=4, held="held_memory", crashes=2), 7),
            progress_checkpoint(PageProgress(page=7, held="work_stalled"), 7),
        ):
            assert store.save_checkpoint(
                PRINCIPAL, key, source, checkpoint, rworld.world.clock.now, lease_until=held
            )
    job = rworld.job()
    with rworld.engine.connect() as connection:
        writer = SqlProjectDocumentContentWriterStore(connection)
        (document,) = writer.resumable_documents(PRINCIPAL, job.project_id)
    assert (document.held, document.held_memory) == ((4, 7), (4,))
    assert resumable_counts([document])["held_memory_pages"] == 1


def test_a_placeholder_is_staged_but_never_counted_or_read_as_a_passage(
    rworld: RWorld,
) -> None:
    """Corrective 4: `jobs.passages` and the staged-passage readers leave placeholders out."""
    rworld.run()
    key, _source, _held = _claimed(rworld)
    marker = Unit("page 2", "[page 2: not yet extracted]", PAGE_PENDING_METHOD, None)
    result = ExtractionResult(
        JobStatus.PARTIAL,
        "pages_pending",
        units=(Unit("page 1", "SYNTHETIC first page", "pdf_text", None), marker),
        total_units=7,
        gaps=("pages 2: pending",),
        retry=True,
    )
    now = rworld.world.clock.now
    outcome = JobOutcome(
        JobStatus.PARTIAL,
        "pages_pending",
        now,
        False,
        result,
        stage(result, ExtractionLimits()),
        0,
        None,
        now,
        now,
        0,
    )
    with extraction_sessions(rworld.engine)() as store:
        store.finish(PRINCIPAL, key, None, outcome)
    with extraction_sessions(rworld.engine)() as store:
        read = store.staged_passages(PRINCIPAL, key)
    assert rworld.job().passages == 1
    assert [row["locator"] for row in read] == ["page 1"]
    with rworld.engine.connect() as connection:
        stored = connection.execute(
            select(passages.c.locator).where(passages.c.sha256 == key[1])
        ).all()
    assert sorted(row.locator for row in stored) == ["page 1", "page 2"]  # staged, as a marker


def test_only_current_checkpoints_count(rworld: RWorld) -> None:
    """Read from another source version, or under another profile: discarded next pass."""
    rworld.run()
    assert _status(rworld) == (1, 4)
    with rworld.engine.begin() as connection:
        connection.execute(update(checkpoints).values(profile="cp1-" + "0" * 16))
    # Still `partial` / `pages_pending`, so resumable; its pending pages come from its gap.
    assert _status(rworld) == (1, 4)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(
                status="extracting",
                claimed_from="partial",
                lease_until=rworld.world.clock.now + timedelta(hours=1),
            )
        )
    assert _status(rworld) == (0, 0)
    with rworld.engine.begin() as connection:
        connection.execute(update(checkpoints).values(profile=_current_pdf_profile()))
    assert _status(rworld) == (1, 4)
    with rworld.engine.begin() as connection:
        connection.execute(update(checkpoints).values(source_version="fv1_" + "9" * 64))
    assert _status(rworld) == (0, 0)


def _current_pdf_profile() -> str:
    limits = ExtractionSettings(**THREE_PAGES).document_limits
    return checkpoint_profile(limits, "pdf")


def test_a_page_read_in_part_round_trips_and_is_never_a_settled_range(rworld: RWorld) -> None:
    """WP-PDI-20d: a page's progress is a checkpoint row of its own page; SQL never
    counts it as settled (the pending pages are unchanged), and it loads back whole."""
    rworld.run()
    before = _status(rworld)
    held = rworld.world.clock.now + timedelta(hours=2)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(status="extracting", claimed_from="partial", lease_until=held)
        )
    job = rworld.job()
    key = (job.project_id, job.sha256, job.extractor_id, job.extractor_version)
    tile = Tile(0, 0, 0, 0, 900, 1100, 0, 0, 900, 1100)
    progress = PageProgress(
        page=4,
        read=(((0, 0), tile, OcrPage("kept words", 91.5)),),
        pending=(((0, 1), tile, 1),),
        lost=(((0, 2), tile),),
        reads=3,
    )
    sessions = extraction_sessions(rworld.engine)
    with sessions() as store:
        source, _checkpoint = store.checkpoints(PRINCIPAL, key)[-1]
        assert store.save_checkpoint(
            PRINCIPAL,
            key,
            source,
            progress_checkpoint(progress, 7),
            rworld.world.clock.now,
            lease_until=held,
        )
    assert rworld.ranges() == [(1, 2), (3, 3), (4, 4)]
    with sessions() as store:
        settled, partial = split_progress(c for _s, c in store.checkpoints(PRINCIPAL, key))
    assert [(c.first_page, c.last_page) for c in settled] == [(1, 2), (3, 3)]
    assert partial == {4: progress}
    with rworld.engine.connect() as connection:
        writer = SqlProjectDocumentContentWriterStore(connection)
        (document,) = writer.resumable_documents(PRINCIPAL, job.project_id)
    assert document.ranges == ((1, 2), (3, 3))
    assert _status(rworld) == before


def test_pending_pages_skip_legacy_rows_and_count_a_progress_only_job(rworld: RWorld) -> None:
    """WP-PDI-20d corrective: a checkpoint holding a legacy `ocr_failed` (or limit) gap is
    read again, so it is not a settled range; a job holding only a page's progress row
    still has every page pending (never 0)."""
    rworld.run()
    assert _status(rworld) == (1, 4)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(checkpoints)
            .where(checkpoints.c.first_page == 3)
            .values(gaps=["pages 3: ocr_failed"])
        )
    assert _status(rworld) == (1, 5)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(checkpoints)
            .where(checkpoints.c.first_page == 3)
            .values(gaps=["pages 3: ocr_time_limit"])
        )
    assert _status(rworld) == (1, 5)
    held = rworld.world.clock.now + timedelta(hours=2)
    with rworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "pdf", jobs.c.total_units == 7)
            .values(status="extracting", claimed_from="partial", lease_until=held)
        )
    job = rworld.job()
    key = (job.project_id, job.sha256, job.extractor_id, job.extractor_version)
    sessions = extraction_sessions(rworld.engine)
    with sessions() as store:
        source, _checkpoint = store.checkpoints(PRINCIPAL, key)[-1]
    with rworld.engine.begin() as connection:
        connection.execute(checkpoints.delete())
    tile = Tile(0, 0, 0, 0, 900, 1100, 0, 0, 900, 1100)
    with sessions() as store:
        assert store.save_checkpoint(
            PRINCIPAL,
            key,
            source,
            progress_checkpoint(PageProgress(page=1, pending=(((0,), tile, 0),), reads=2), 7),
            rworld.world.clock.now,
            lease_until=held,
        )
    assert _status(rworld) == (1, 7)


# --- WP-PDI-20e corrective 1: real unit windows through the table's CHECKs -------------------

#: One unit per line, paragraph or row (`target_passage_chars` 10), three a pass.
UNIT_PACE: Final = {"limits": ExtractionLimits(max_passages=3, target_passage_chars=10)}
ROWS: Final = "".join(f"synthetic text row {n:02d}\n" for n in range(1, 13)).encode()
MAIL: Final = (
    b"From: synthetic@example.invalid\r\nTo: team@example.invalid\r\n"
    b"Subject: Synthetic weekly note\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    + b"".join(f"synthetic mail line {n:02d}\r\n".encode() for n in range(1, 10))
)


def _unit_team() -> dict[str, tuple[bytes | None, str | None, bytes | None]]:
    from tests.unit.test_project_document_extraction import docx, para, xlsx

    long_docx = docx("".join(para(f"synthetic paragraph {n:02d}") for n in range(1, 13)))
    sheet = xlsx(
        "".join(
            f'<row r="{n}"><c r="A{n}" t="inlineStr"><is><t>synthetic cell {n:02d}</t></is>'
            "</c></row>"
            for n in range(1, 13)
        )
    )
    return {
        **TEAM,
        "A/bid.xlsx": (sheet, g(22, 1), sheet),
        "B/letter.docx": (long_docx, None, None),
        "B/rows.txt": (ROWS, None, None),
        "B/mail.eml": (MAIL, None, None),
    }


@pytest.fixture
def uworld(
    migrated_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[RWorld]:
    yield _rworld(migrated_engine, tmp_path, monkeypatch, _unit_team())


UNIT_EXTRACTORS: Final = ("text", "eml", "docx", "xlsx")


def _unit_rows(uworld: RWorld) -> dict[str, Any]:
    with uworld.engine.connect() as connection:
        rows = connection.execute(select(jobs).where(jobs.c.extractor_id.in_(UNIT_EXTRACTORS)))
        return {row.extractor_id: row for row in rows}


def test_real_unit_windows_are_checkpointed_and_read_to_the_end(uworld: RWorld) -> None:
    """A real text, e-mail, Word and Excel window each saved through the table's
    CHECKs (`inspected` within its range), resumed pass after pass to the end."""
    seen: dict[str, set[tuple[int, int, int]]] = {name: set() for name in UNIT_EXTRACTORS}
    for _ in range(8):
        counts = uworld.run(max_seconds=100.0, **UNIT_PACE)
        assert counts.get("extractor_raised", 0) == 0, counts
        with uworld.engine.connect() as connection:
            for row in connection.execute(
                select(
                    checkpoints.c.extractor_id,
                    checkpoints.c.first_page,
                    checkpoints.c.last_page,
                    checkpoints.c.inspected,
                ).where(checkpoints.c.extractor_id.in_(UNIT_EXTRACTORS))
            ):
                assert row.inspected == row.last_page - row.first_page + 1
                seen[row.extractor_id].add((row.first_page, row.last_page, row.inspected))
        if all(row.status == "staged" for row in _unit_rows(uworld).values()):
            break
        uworld.world.clock.tick()
    rows = _unit_rows(uworld)
    assert {name: row.status for name, row in rows.items()} == dict.fromkeys(
        UNIT_EXTRACTORS, "staged"
    )
    assert all((1, 3, 3) in found for found in seen.values()), seen
    assert all(len(found) >= 3 for found in seen.values()), seen
    assert uworld.ranges_of(list(UNIT_EXTRACTORS)) == []  # settled: dropped
    with uworld.engine.connect() as connection:
        texts = {
            name: "\n".join(
                connection.execute(
                    select(passages.c.text)
                    .where(passages.c.extractor_id == name)
                    .order_by(passages.c.ordinal)
                ).scalars()
            )
            for name in UNIT_EXTRACTORS
        }
    for name, word in (("text", "text row"), ("docx", "paragraph"), ("xlsx", "cell")):
        assert all(f"synthetic {word} {n:02d}" in texts[name] for n in range(1, 13)), name
    assert all(f"synthetic mail line {n:02d}" in texts["eml"] for n in range(1, 10))
    assert "Synthetic weekly note" in texts["eml"]


def test_a_long_unit_document_is_restaged_only_at_its_restage_points(uworld: RWorld) -> None:
    """Twelve windows: staged on the first, the tenth and the last, streamed from
    the stored checkpoints, never rewritten whole on every pass."""
    pace = {"limits": ExtractionLimits(max_passages=1, target_passage_chars=10)}
    staged: list[int] = []
    inspected: list[int] = []
    for _ in range(14):
        uworld.run(max_seconds=100.0, **pace)
        row = _unit_rows(uworld)["text"]
        staged.append(row.passages)
        inspected.append(row.inspected_units)
        if row.status == "staged":
            break
        assert row.reason == "pages_pending"
        # Corrective 2: a deferred restage records how far it read.
        assert list(row.gaps) == [f"units {row.inspected_units + 1}+: pending"]
        uworld.world.clock.tick()
    assert staged == [1] * 9 + [10, 10, 12]
    assert inspected == list(range(1, 13))
    with uworld.engine.connect() as connection:
        texts = connection.execute(
            select(passages.c.text).where(passages.c.extractor_id == "text")
        ).scalars()
        text = "\n".join(texts)
    assert all(f"synthetic text row {n:02d}" in text for n in range(1, 13))


def test_a_chain_dropped_under_the_staging_rolls_back_and_defers_uncounted(
    uworld: RWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP-PDI-20e corrective 2: a checkpoint dropped by another writer while a
    streamed staging reads it back: the staging's transaction rolls back (the
    staged passages stand), the job is deferred `chain_changed`, never counted."""
    pace = {"limits": ExtractionLimits(max_passages=1, target_passage_chars=10)}
    for _ in range(9):  # to the pass before the tenth window's restage
        uworld.run(max_seconds=100.0, **pace)
        uworld.world.clock.tick()
    before = _unit_rows(uworld)["text"]
    with uworld.engine.connect() as connection:
        kept = connection.execute(
            select(passages.c.text).where(passages.c.sha256 == before.sha256)
        ).scalars()
        staged_before = sorted(kept)
    original = SqlProjectDocumentExtractionStore.checkpoints

    def dropped(self: Any, principal_id: str, key: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if kwargs.get("limit") is not None and key[1] == before.sha256:
            with uworld.engine.begin() as connection:  # another writer, committed
                connection.execute(checkpoints.delete().where(checkpoints.c.sha256 == key[1]))
        return original(self, principal_id, key, **kwargs)

    monkeypatch.setattr(SqlProjectDocumentExtractionStore, "checkpoints", dropped)
    counts = uworld.run(max_seconds=100.0, **pace)
    row = _unit_rows(uworld)["text"]
    assert counts["chain_changed"] == 1
    assert (row.status, row.reason, row.failures) == ("deferred", "chain_changed", 0)
    assert (row.passages, row.staged_attempt) == (before.passages, before.staged_attempt)
    with uworld.engine.connect() as connection:
        after = connection.execute(
            select(passages.c.text).where(passages.c.sha256 == before.sha256)
        ).scalars()
        assert sorted(after) == staged_before
    monkeypatch.setattr(SqlProjectDocumentExtractionStore, "checkpoints", original)
    for _ in range(14):  # read again from the start, never counted
        uworld.world.clock.tick()
        uworld.run(max_seconds=100.0, **pace)
        if _unit_rows(uworld)["text"].status == "staged":
            break
    row = _unit_rows(uworld)["text"]
    assert (row.status, row.failures, row.passages) == ("staged", 0, 12)


def test_an_archive_past_its_bounds_waits_visibly_and_a_failed_one_is_reopened(
    uworld: RWorld,
) -> None:
    bounded = {"limits": ExtractionLimits(max_archive_bytes=16)}
    uworld.run(max_seconds=100.0, **bounded)
    row = _unit_rows(uworld)["xlsx"]
    assert (row.status, row.reason) == ("deferred", "archive_limits_exceeded")
    assert list(row.gaps) == ["archive: archive_limits_exceeded"]
    with uworld.engine.begin() as connection:
        connection.execute(
            update(jobs)
            .where(jobs.c.extractor_id == "xlsx")
            .values(status="failed", reason="archive_limits_exceeded", next_attempt_at=None)
        )
    counts = uworld.run(max_seconds=100.0)
    assert counts.get("archive_elevated_retry", 0) == 0  # within the default bounds now
    assert _unit_rows(uworld)["xlsx"].status == "staged"


def test_a_document_the_scratch_cannot_hold_waits_visibly(
    uworld: RWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ProtectedScratch, "free_bytes", lambda _self: 0)
    counts = uworld.run(max_seconds=100.0)
    assert counts.get("deferred_scratch_headroom", 0) >= 4
    rows = _unit_rows(uworld)
    assert {row.reason for row in rows.values()} == {"scratch_headroom"}
    assert all(row.status == "deferred" for row in rows.values())


def test_an_unstaged_result_records_at_most_the_table_s_thousand_gaps(uworld: RWorld) -> None:
    """A job with nothing staged shows its attempt's gaps, bounded as a staging's
    (the jobs table admits 1000; the last one says how many more)."""
    uworld.run(max_seconds=100.0)
    with uworld.engine.begin() as connection:  # the text job, back to nothing staged
        job = connection.execute(select(jobs).where(jobs.c.extractor_id == "text")).one()
        connection.execute(passages.delete().where(passages.c.sha256 == job.sha256))
        connection.execute(update(jobs).where(jobs.c.sha256 == job.sha256).values(passages=0))
    key = (job.project_id, job.sha256, job.extractor_id, job.extractor_version)
    now = uworld.world.clock.now
    gaps = tuple(f"part {n}: synthetic_gap" for n in range(1, 1502))
    result = ExtractionResult(JobStatus.DEFERRED, "extraction_timeout", gaps=gaps)
    outcome = JobOutcome(
        JobStatus.DEFERRED, "extraction_timeout", now, False, result, None, 0, None, now, now, 0
    )
    with extraction_sessions(uworld.engine)() as store:
        store.finish(PRINCIPAL, key, None, outcome)
    with uworld.engine.connect() as connection:
        recorded = connection.execute(select(jobs.c.gaps).where(jobs.c.sha256 == job.sha256))
        (found,) = recorded.scalars().all()
    assert len(found) == 1000 and found[-1] == "gaps_truncated: 502 more"
