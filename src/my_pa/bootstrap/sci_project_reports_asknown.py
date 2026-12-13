"""Composition of the SCI-WP02 project-reports as-known-at adapter.

Every read runs on a `READ ONLY` connection (`postgresql_readonly`), so the
adapter cannot write even through a mistake in its SQL; the connection's
implicit transaction is rolled back when it closes. No capability, switch or
client is wired here (SCI-WP02 slice 1).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine

from my_pa.application.sci_project_reports_asknown import ProjectReportsAsKnownAt
from my_pa.infrastructure.persistence.sci_project_report_history import SqlProjectReportHistory

__all__ = ["project_reports_as_known_at"]


def project_reports_as_known_at(engine: Engine) -> ProjectReportsAsKnownAt:
    readonly = engine.execution_options(postgresql_readonly=True)

    @contextmanager
    def history() -> Iterator[SqlProjectReportHistory]:
        with readonly.connect() as connection:
            yield SqlProjectReportHistory(connection)

    return ProjectReportsAsKnownAt(history=history)
