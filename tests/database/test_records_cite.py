"""WP-CITE against a live server: `records.cite`, cited reads and bare-id enforcement.

The `database` tier, on a disposable head-migrated clone. What only a database
can show:

* `records.cite` end to end through `normalize` and `ApplicationService.invoke`:
  the caller's own records cited from their stored values (a message by its
  subject, its sender's canonical entity name and its sent time in Eastern
  time), another Principal's record, a missing record and an internal-only kind
  all answering `unavailable` alike, and the audit row the revision admits;
* a remote caller cited only the kinds it holds a read grant on;
* a cited read (`tasks.read`) answering `citation` beside the record's id;
* `MY_PA_CITATION_ENFORCEMENT` on `meetings.update` notes: `warn` writes and
  warns, `refuse` writes nothing and lists the ids with their citations, `off`
  neither scans nor warns.

Every identifier, name, address and text here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from sqlalchemy import Engine, insert, select

from my_pa.adapters.normalization import normalize
from my_pa.application.errors import InvalidRequestError
from my_pa.application.service import ApplicationService
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.citation import CitationEnforcement, find_bare_ids
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.tables import (
    audit_events,
    entities,
    meetings,
    source_entity_links,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document
from tests.database.communications_search_world import World as MailWorld
from tests.database.test_embedding_chunks import seed_task

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 11, 12, tzinfo=UTC)
CITE: Final = "records.cite"
CLIENT: Final = "synthetic-remote-client"


def _principal(engine: Engine) -> str:
    with engine.begin() as connection:
        return _insert_partition(connection).principal.principal_id


def _entity(engine: Engine, principal: str, name: str, kind: str = "person") -> str:
    entity_id = issue_identifier(IdKind.ENTITY)
    with engine.begin() as connection:
        connection.execute(
            insert(entities).values(
                entity_id=entity_id,
                principal_id=principal,
                entity_type=kind,
                canonical_name=name.lower(),
                display_name=name,
            )
        )
    return entity_id


def _meeting(engine: Engine, principal: str, title: str) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=principal,
                title=title,
                # 13:00 UTC on a winter day is 08:00 Eastern.
                start_at=datetime(2026, 12, 4, 13, tzinfo=UTC),
                timezone_name="America/New_York",
                status="scheduled",
                version=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    return meeting_id


@dataclass
class World:
    engine: Engine
    audit_engine: Engine
    mine: str

    def service(
        self, enforcement: CitationEnforcement = CitationEnforcement.WARN
    ) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            communications_enabled=True,
            # The entity plane is served, so an entity is cited by grant.
            relationship_intelligence_enabled=True,
            citation_enforcement=enforcement,
        )

    def call(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        grants: frozenset[tuple[Capability, Purpose | None]] | None = None,
        enforcement: CitationEnforcement = CitationEnforcement.WARN,
    ) -> ResponseEnvelope:
        principal = Principal(self.mine, PrincipalKind.OPERATOR, authenticated=True)
        metadata, command = normalize(name, document(Capability(name), self.mine, payload))
        service = self.service(enforcement)
        if grants is None:
            return service.invoke(metadata, command, principal=principal)
        return service.invoke(
            metadata,
            command,
            principal=principal,
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=grants,
            authenticated_client_id=CLIENT,
        )

    def ok(self, name: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        envelope = self.call(name, payload, **kwargs)
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result


@pytest.fixture
def world(disposable_database: str) -> Iterator[World]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    try:
        yield World(engine, audit_engine, _principal(engine))
    finally:
        engine.dispose()
        audit_engine.dispose()


def _grant(capability: Capability) -> tuple[Capability, Purpose]:
    return (capability, min(permitted_purposes(capability), key=lambda purpose: purpose.value))


def _seed(world: World) -> dict[str, str]:
    jo = _entity(world.engine, world.mine, "Jo Sample")
    mail = MailWorld(world.engine, principal_id=world.mine, tag="cite").message(
        1,
        subject="Steel | shop [drawings]",
        text="Synthetic body.",
        # 2026-12-03 15:45 UTC is 10:45 Eastern (EST).
        when=datetime(2026, 12, 3, 15, 45, tzinfo=UTC),
        participants=(("from", "jo@example.invalid"),),
    )
    with world.engine.begin() as connection:
        connection.execute(
            insert(source_entity_links).values(
                principal_id=world.mine,
                source_kind="communication_message",
                source_id=mail,
                entity_id=jo,
                role="sender",
                method="email_exact",
                created_at=NOW,
            )
        )
    return {
        "jo": jo,
        "mail": mail,
        "meeting": _meeting(world.engine, world.mine, "Synthetic OAC"),
        "task": seed_task(world.engine, world.mine, "Send the synthetic RFI log"),
    }


def test_records_cite_answers_each_own_record_and_nothing_else(world: World) -> None:
    seeded = _seed(world)
    theirs = _principal(world.engine)
    foreign = seed_task(world.engine, theirs, "Their task")
    missing = issue_identifier(IdKind.TASK)
    internal = issue_identifier(IdKind.AUDIT)
    asked = [seeded["mail"], seeded["meeting"], seeded["task"], seeded["jo"], foreign, missing]
    asked.append(internal)

    result = world.ok(CITE, {"record_ids": asked})

    by_id = {entry["record_id"]: entry for entry in result["citations"]}
    assert [entry["record_id"] for entry in result["citations"]] == asked
    assert by_id[seeded["mail"]]["citation"] == (
        f"[{seeded['mail']} | email_Steel \\| shop \\[drawings\\]_Jo Sample_12/03/26_10:45]"
    )
    assert by_id[seeded["meeting"]]["citation"] == (
        f"[{seeded['meeting']} | notes_Synthetic OAC_12/04/26_08:00]"
    )
    assert by_id[seeded["task"]]["citation"] == (
        f"[{seeded['task']} | task_Send the synthetic RFI log]"
    )
    assert by_id[seeded["jo"]]["citation"] == f"[{seeded['jo']} | entity_Jo Sample_person]"
    # Another Principal's, a missing and an internal-only id: the same neutral answer.
    for record_id in (foreign, missing, internal):
        assert by_id[record_id] == {
            "record_id": record_id,
            "citation": None,
            "status": "unavailable",
        }
    with world.engine.connect() as connection:
        audited = connection.execute(
            select(audit_events.c.capability, audit_events.c.purpose).where(
                audit_events.c.capability == CITE
            )
        ).all()
    assert [(row.capability, row.purpose) for row in audited] == [(CITE, "record_lineage_read")]


def test_a_remote_caller_is_cited_only_the_kinds_it_may_read(world: World) -> None:
    seeded = _seed(world)
    grants = frozenset({_grant(Capability.RECORDS_CITE), _grant(Capability.TASKS_READ)})
    result = world.ok(CITE, {"record_ids": [seeded["task"], seeded["meeting"]]}, grants=grants)
    first, second = result["citations"]
    assert first["citation"] == f"[{seeded['task']} | task_Send the synthetic RFI log]"
    assert second == {"record_id": seeded["meeting"], "citation": None, "status": "unavailable"}


def test_a_remote_caller_without_the_grant_is_refused(world: World) -> None:
    seeded = _seed(world)
    envelope = world.call(
        CITE, {"record_ids": [seeded["task"]]}, grants=frozenset({_grant(Capability.TASKS_READ)})
    )
    assert envelope.error is not None
    assert envelope.error.code.value in {"unsupported", "denied"}


def test_a_malformed_request_is_invalid(world: World) -> None:
    for record_ids in ([], ["not-an-id"], [f"tsk_{index:032x}" for index in range(51)]):
        with pytest.raises(InvalidRequestError):
            world.call(CITE, {"record_ids": record_ids})


def test_a_cited_read_answers_the_citation_beside_the_record_id(world: World) -> None:
    seeded = _seed(world)
    result = world.ok("tasks.read", {"task_id": seeded["task"]})
    task = result["task"]
    assert task["task_id"] == seeded["task"]
    assert task["citation"] == f"[{seeded['task']} | task_Send the synthetic RFI log]"
    meeting = world.ok("meetings.read", {"meeting_id": seeded["meeting"]})
    assert f"[{seeded['meeting']} | notes_Synthetic OAC_12/04/26_08:00]" in str(meeting)


def _notes(world: World, meeting_id: str, text: str, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
    with world.engine.connect() as connection:
        version = connection.execute(
            select(meetings.c.version).where(meetings.c.meeting_id == meeting_id)
        ).scalar_one()
    return world.ok(
        "meetings.update",
        {
            "meeting_id": meeting_id,
            "expected_version": version,
            "idempotency_key": issue_identifier(IdKind.OPERATION),
            "notes_mode": "replace",
            "notes_markdown": text,
        },
        **kwargs,
    )


def test_enforcement_warns_by_default_refuses_when_set_and_is_off_when_off(world: World) -> None:
    seeded = _seed(world)
    task = seeded["task"]
    cited_task = f"[{task} | task_Send the synthetic RFI log]"
    meeting = seeded["meeting"]

    # A citation is not a bare id: accepted without a warning.
    clean = _notes(world, meeting, f"Follow up on {cited_task}.")
    assert "citation_warning" not in clean

    warned = _notes(world, meeting, f"Follow up on {task}.")
    assert warned["citation_warning"] == {
        "code": "bare_record_id",
        "bare_record_ids": [{"record_id": task, "citation": cited_task}],
        "truncated": False,
    }

    with world.engine.connect() as connection:
        before = connection.execute(
            select(meetings.c.version).where(meetings.c.meeting_id == meeting)
        ).scalar_one()
    refused = _notes(world, meeting, f"Again {task}.", enforcement=CitationEnforcement.REFUSE)
    assert refused == {
        "outcome": "refused",
        "code": "bare_record_id",
        "bare_record_ids": [{"record_id": task, "citation": cited_task}],
        "truncated": False,
    }
    with world.engine.connect() as connection:
        after = connection.execute(
            select(meetings.c.version).where(meetings.c.meeting_id == meeting)
        ).scalar_one()
    assert after == before  # nothing was written

    off = _notes(world, meeting, f"Off {task}.", enforcement=CitationEnforcement.OFF)
    assert "citation_warning" not in off
    assert find_bare_ids(f"Off {task}.") == (task,)
