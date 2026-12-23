"""WP-NIX-6: a job failed only on limits, before a limit only deferred, is read again.

Two PDFs in the owner's corpus were made `failed` (`retries_exhausted`) on
2026-12-14 after four `resource_limit` deferrals, a rule WP-PDI-20d retired (a
limit now only defers). Such a job is reopened once, its failure count cleared,
and read; a job with any other kind of failure stays failed. Synthetic library.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import Engine, delete, select, update

from my_pa.infrastructure.persistence.tables import (
    project_document_extraction_attempts,
    project_document_extraction_jobs,
)
from tests.database.test_project_document_extraction import XWorld
from tests.database.test_project_document_extraction import xworld as xworld

pytestmark = pytest.mark.database

jobs = project_document_extraction_jobs
attempts = project_document_extraction_attempts


def _fail_on(engine: Engine, extractor: str, reasons: list[str]) -> str:
    """Make `extractor`'s first read job `failed` (`retries_exhausted`) after `reasons`."""
    with engine.begin() as connection:
        job = connection.execute(
            select(jobs)
            .where(jobs.c.extractor_id == extractor, jobs.c.status == "staged")
            .order_by(jobs.c.sha256)
        ).first()
        assert job is not None
        key = (
            jobs.c.principal_id == job.principal_id,
            jobs.c.project_id == job.project_id,
            jobs.c.sha256 == job.sha256,
            jobs.c.extractor_id == job.extractor_id,
            jobs.c.extractor_version == job.extractor_version,
        )
        connection.execute(
            update(jobs)
            .where(*key)
            .values(
                status="failed",
                reason="retries_exhausted",
                failures=len(reasons),
                attempts=len(reasons) + 1,
                next_attempt_at=None,
            )
        )
        connection.execute(
            delete(attempts).where(
                attempts.c.principal_id == job.principal_id,
                attempts.c.project_id == job.project_id,
                attempts.c.sha256 == job.sha256,
                attempts.c.extractor_id == job.extractor_id,
                attempts.c.extractor_version == job.extractor_version,
            )
        )
        started = job.updated_at - timedelta(days=9)
        for number, reason in enumerate([*reasons, "retries_exhausted"], start=1):
            connection.execute(
                attempts.insert().values(
                    principal_id=job.principal_id,
                    project_id=job.project_id,
                    sha256=job.sha256,
                    extractor_id=job.extractor_id,
                    extractor_version=job.extractor_version,
                    attempt=number,
                    status="failed" if reason == "retries_exhausted" else "deferred",
                    reason=reason,
                    bytes_read=0,
                    pages=0,
                    ocr_pages=0,
                    started_at=started,
                    finished_at=started,
                    duration_ms=20_000,
                )
            )
        return str(job.sha256)


def _job(engine: Engine, sha: str) -> tuple[str, str | None, int]:
    with engine.connect() as connection:
        row = connection.execute(select(jobs).where(jobs.c.sha256 == sha)).one()
    return row.status, row.reason, row.failures


def test_a_job_failed_only_on_limits_is_reopened_and_read(xworld: XWorld) -> None:
    xworld.run()
    sha = _fail_on(xworld.engine, "pdf", ["resource_limit"] * 3)
    xworld.run()
    status, reason, failures = _job(xworld.engine, sha)
    assert (status, failures) == ("staged", 0), reason


def test_a_job_with_a_counted_failure_stays_failed(xworld: XWorld) -> None:
    xworld.run()
    sha = _fail_on(xworld.engine, "pdf", ["resource_limit", "extractor_error", "resource_limit"])
    xworld.run()
    assert _job(xworld.engine, sha) == ("failed", "retries_exhausted", 3)
