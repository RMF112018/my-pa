"""Exact note ancestry through the real meeting repository on PostgreSQL."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict
from hashlib import sha256

import pytest
from sqlalchemy import event

from my_pa.application.meeting_note_lineage import NoteRevision, verified_note_lineage
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.meeting.model import MeetingNotesMode
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.database.lineage_issue_harness import OTHER_PRINCIPAL, PRINCIPAL, LineageRuntime
from tests.database.lineage_record_harness import meeting, revise_notes

pytestmark = pytest.mark.database


@pytest.fixture
def runtime(disposable_database: str) -> Iterator[LineageRuntime]:
    composed = LineageRuntime(disposable_database)
    try:
        yield composed
    finally:
        composed.close()


@pytest.fixture
def note_chain(runtime: LineageRuntime) -> tuple[str, tuple[NoteRevision, ...]]:
    original = "Synthetic original note."
    addition = "Synthetic append with café."
    replacement = "Synthetic replacement note."
    meeting_id, first = meeting(runtime, "revision-chain", body=original)
    second = revise_notes(
        runtime, meeting_id, "revision-append", body=addition, mode=MeetingNotesMode.APPEND
    )
    third = revise_notes(
        runtime, meeting_id, "revision-replace", body=replacement, mode=MeetingNotesMode.REPLACE
    )
    versions = (first, second, third)
    bodies = (original, f"{original}\n\n{addition}", replacement)
    return meeting_id, tuple(
        NoteRevision(version_id, ordinal, sha256(body.encode("utf-8")).hexdigest())
        for ordinal, (version_id, body) in enumerate(zip(versions, bodies, strict=True), start=1)
    )


def test_exact_pins_across_append_and_replace(
    runtime: LineageRuntime, note_chain: tuple[str, tuple[NoteRevision, ...]]
) -> None:
    meeting_id, revisions = note_chain
    with SqlAlchemyUnitOfWork(
        runtime.engine, audit=SqlAlchemyAuditSink(runtime.audit_engine)
    ) as uow:
        for pin in revisions:
            actual = verified_note_lineage(
                uow.meetings,
                principal_id=PRINCIPAL,
                meeting_id=meeting_id,
                note_version_id=pin.note_version_id,
                expected_sha256=pin.content_sha256,
                max_versions=pin.version_number,
            )
            assert actual == tuple(reversed(revisions[: pin.version_number]))
            assert all(
                set(asdict(revision)) == {"note_version_id", "version_number", "content_sha256"}
                for revision in actual
            )


def test_unsubstantiated_pins_do_not_substitute_the_current_note(
    runtime: LineageRuntime, note_chain: tuple[str, tuple[NoteRevision, ...]]
) -> None:
    meeting_id, (original, _, latest) = note_chain
    sibling_meeting, _ = meeting(runtime, "sibling", body="Synthetic sibling note.")
    missing_version = issue_identifier(IdKind.MEETING_NOTE_VERSION)
    with SqlAlchemyUnitOfWork(
        runtime.engine, audit=SqlAlchemyAuditSink(runtime.audit_engine)
    ) as uow:
        for principal, parent, version_id, digest in (
            (PRINCIPAL, sibling_meeting, original.note_version_id, original.content_sha256),
            (OTHER_PRINCIPAL, meeting_id, original.note_version_id, original.content_sha256),
            (PRINCIPAL, meeting_id, original.note_version_id, latest.content_sha256),
            (PRINCIPAL, meeting_id, missing_version, latest.content_sha256),
        ):
            assert (
                verified_note_lineage(
                    uow.meetings,
                    principal_id=principal,
                    meeting_id=parent,
                    note_version_id=version_id,
                    expected_sha256=digest,
                    max_versions=3,
                )
                is None
            )


def test_native_reads_respect_the_revision_budget(
    runtime: LineageRuntime, note_chain: tuple[str, tuple[NoteRevision, ...]]
) -> None:
    meeting_id, revisions = note_chain
    latest = revisions[-1]
    statements: list[str] = []

    def record_statement(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: object,
    ) -> None:
        statements.append(statement)

    with SqlAlchemyUnitOfWork(
        runtime.engine, audit=SqlAlchemyAuditSink(runtime.audit_engine)
    ) as uow:
        event.listen(runtime.engine, "before_cursor_execute", record_statement)
        try:
            for budget, expected, read_count in (
                (2, None, 1),
                (3, tuple(reversed(revisions)), 3),
            ):
                statements.clear()
                assert (
                    verified_note_lineage(
                        uow.meetings,
                        principal_id=PRINCIPAL,
                        meeting_id=meeting_id,
                        note_version_id=latest.note_version_id,
                        expected_sha256=latest.content_sha256,
                        max_versions=budget,
                    )
                    == expected
                )
                assert len(statements) == read_count
                assert all(
                    statement.lstrip().upper().startswith("SELECT") for statement in statements
                )
        finally:
            event.remove(runtime.engine, "before_cursor_execute", record_statement)
