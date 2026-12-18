"""Verify real Meeting prep revision pins in disposable PostgreSQL."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from hashlib import sha256

import pytest
from sqlalchemy import Engine

from my_pa.application.prep_version_pin import PrepVersionMetadata, verify_prep_version_pin
from my_pa.contracts.ports import MeetingPrepRecord, MeetingRepository
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.database.test_meeting_prep_persistence import _write_chain

pytestmark = pytest.mark.database

FIRST_BODY = "Synthetic first prep — café.\n"
SECOND_BODY = "Synthetic revised prep.\n"


@contextmanager
def _read_snapshot(engine: Engine) -> Iterator[MeetingRepository]:
    reader = engine.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
    with SqlAlchemyUnitOfWork(reader, audit=SqlAlchemyAuditSink(engine)) as uow:
        yield uow.meetings


def _verify(
    meetings: MeetingRepository, principal: str, pin: MeetingPrepRecord
) -> PrepVersionMetadata | None:
    return verify_prep_version_pin(
        meetings,
        principal_id=principal,
        meeting_id=pin.meeting_id,
        prep_version_id=pin.prep_version_id,
        version_number=pin.version_number,
        expected_sha256=pin.content_sha256,
    )


def test_exact_stored_revisions_preserve_predecessor_and_currentness(db_engine: Engine) -> None:
    owner = issue_identifier(IdKind.PRINCIPAL)
    meeting, (first, second) = _write_chain(
        db_engine, owner, "Synthetic two-version prep", (FIRST_BODY, SECOND_BODY)
    )

    with _read_snapshot(db_engine) as meetings:
        older = _verify(meetings, owner, first)
        newer = _verify(meetings, owner, second)

    assert older is not None
    assert asdict(older) == {
        "meeting_id": meeting.meeting_id,
        "prep_version_id": first.prep_version_id,
        "version_number": 1,
        "content_sha256": sha256(FIRST_BODY.encode("utf-8")).hexdigest(),
        "supersedes_prep_version_id": None,
        "is_current": False,
    }
    assert newer is not None
    assert asdict(newer) == {
        "meeting_id": meeting.meeting_id,
        "prep_version_id": second.prep_version_id,
        "version_number": 2,
        "content_sha256": sha256(SECOND_BODY.encode("utf-8")).hexdigest(),
        "supersedes_prep_version_id": first.prep_version_id,
        "is_current": True,
    }


def test_wrong_parent_owner_and_missing_or_altered_pin_are_unavailable(db_engine: Engine) -> None:
    owner = issue_identifier(IdKind.PRINCIPAL)
    other = issue_identifier(IdKind.PRINCIPAL)
    _, (first, second) = _write_chain(
        db_engine, owner, "Synthetic owner", (FIRST_BODY, SECOND_BODY)
    )
    sibling, _ = _write_chain(db_engine, owner, "Synthetic sibling", (FIRST_BODY, SECOND_BODY))
    _, (foreign,) = _write_chain(db_engine, other, "Synthetic foreign", (FIRST_BODY,))

    with _read_snapshot(db_engine) as meetings:
        for principal, pin in (
            (owner, replace(second, meeting_id=sibling.meeting_id)),
            (owner, replace(second, prep_version_id=first.prep_version_id)),
            (owner, replace(second, content_sha256=first.content_sha256)),
            (owner, replace(second, version_number=1)),
            (owner, replace(second, version_number=3)),
            (owner, replace(second, meeting_id=issue_identifier(IdKind.MEETING))),
            (other, second),
            (owner, foreign),
        ):
            assert _verify(meetings, principal, pin) is None

        assert _verify(meetings, owner, first) is not None
        assert _verify(meetings, owner, second) is not None
