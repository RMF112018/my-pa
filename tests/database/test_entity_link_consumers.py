"""WP-ELR-2a: the two entity link consumers against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database can
show:

* `SqlChunkRepository.nearest`'s entity prefilter: only sources linked to *any*
  named entity in one of the roles, in the caller's own partition (another
  Principal's link on a source with the same kind and id never admits it), with
  `mention` left out unless named, and no predicate at all without a filter;
* `knowledge.semantic_search` end to end through `normalize` and
  `ApplicationService.invoke`: the filter narrows the hits and names the kinds
  that carry no links;
* `knowledge.entity_links.read` end to end: the entity, the counts, newest-first
  keyset pages to the end, a mail subject and a Meeting title as labels only
  where the caller may read the kind, `mention` opt-in, `not_found` for an entity
  of another Principal, and the audit row the revision admits.

Every identifier, name, address and text here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, insert, select

from my_pa.adapters.normalization import normalize
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.local_model import index_reader
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.search.semantic_sources import CHUNKING_VERSION, SemanticSourceKind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.constraints import SqlAlchemyConstraintManagementUnitOfWork
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository, pack_vector
from my_pa.infrastructure.persistence.tables import (
    audit_events,
    embedding_chunks,
    entities,
    meetings,
    source_entity_links,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document
from tests.database.communications_search_world import World as MailWorld
from tests.database.test_embedding_chunks import MODEL, FakeModel, seed_task, sweeper
from tests.database.test_knowledge_assertion_repository import KnowledgeRuntime, new_principal
from tests.security.test_knowledge_assertion_disclosure import link, seed_external, seed_profile

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 10, 12, tzinfo=UTC)
SEARCH: Final = "knowledge.semantic_search"
READ: Final = "knowledge.entity_links.read"
CLIENT: Final = "synthetic-remote-client"
K = SemanticSourceKind


# --- seeding -----------------------------------------------------------------------------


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


def _link(
    engine: Engine,
    principal: str,
    kind: SemanticSourceKind,
    source_id: str,
    entity_id: str,
    role: str,
    method: str = "email_exact",
) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(source_entity_links).values(
                principal_id=principal,
                source_kind=kind.value,
                source_id=source_id,
                entity_id=entity_id,
                role=role,
                method=method,
                created_at=NOW,
            )
        )


def _chunk(
    engine: Engine,
    principal: str,
    kind: SemanticSourceKind,
    source_id: str,
    vector: tuple[float, ...] = (1.0, 0.0, 0.0),
    when: datetime | None = None,
) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(embedding_chunks).values(
                principal_id=principal,
                source_kind=kind.value,
                source_id=source_id,
                source_version="1",
                chunk_no=0,
                model=MODEL,
                dims=len(vector),
                vector=pack_vector(vector),
                text_digest="0" * 64,
                derived=False,
                item_time=when,
                chunking_version=CHUNKING_VERSION,
                created_at=NOW,
            )
        )


def _meeting(engine: Engine, principal: str, title: str) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=principal,
                title=title,
                start_at=datetime(2026, 12, 4, 13, tzinfo=UTC),
                timezone_name="UTC",
                status="scheduled",
                version=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
    return meeting_id


def _principal(engine: Engine) -> str:
    with engine.begin() as connection:
        return _insert_partition(connection).principal.principal_id


# --- the prefilter ----------------------------------------------------------------------


def _nearest(engine: Engine, principal: str, **kwargs: Any) -> list[str]:  # noqa: ANN401
    with engine.begin() as connection:
        hits = SqlChunkRepository(connection).nearest(
            principal,
            (1.0, 0.0, 0.0),
            model=MODEL,
            source_kinds=[K.TASK, K.COMMUNICATION_MESSAGE],
            limit=10,
            best_per_source=True,
            **kwargs,
        )
    return sorted(hit.source_id for hit in hits)


def test_the_prefilter_admits_any_named_entity_in_a_participant_role(
    disposable_database: str,
) -> None:
    engine = create_database_engine(disposable_database)
    try:
        mine = _principal(engine)
        theirs = _principal(engine)
        jo = _entity(engine, mine, "Jo Sample")
        sam = _entity(engine, mine, "Sam Example")
        stranger = _entity(engine, theirs, "Jo Sample")
        for source in ("tsk_elrprefilter01", "tsk_elrprefilter02", "tsk_elrprefilter03"):
            _chunk(engine, mine, K.TASK, source)
        _chunk(engine, mine, K.COMMUNICATION_MESSAGE, "cmsg_elrprefilter01")
        _chunk(engine, mine, K.TASK, "tsk_elrprefilter04")
        _link(engine, mine, K.TASK, "tsk_elrprefilter01", jo, "member", "name_exact")
        _link(engine, mine, K.COMMUNICATION_MESSAGE, "cmsg_elrprefilter01", sam, "sender")
        # Only a mention: out by default.
        _link(engine, mine, K.TASK, "tsk_elrprefilter02", jo, "mention", "name_exact")
        # The other Principal links ITS entity to a source with the same kind and id.
        _link(engine, theirs, K.TASK, "tsk_elrprefilter03", stranger, "member", "name_exact")
        participant = ["sender", "recipient", "cc", "attendee", "organizer", "speaker"]
        participant += ["member", "author", "bic", "responsible"]

        everything = _nearest(engine, mine)
        assert everything == [
            "cmsg_elrprefilter01",
            "tsk_elrprefilter01",
            "tsk_elrprefilter02",
            "tsk_elrprefilter03",
            "tsk_elrprefilter04",
        ]
        assert _nearest(engine, mine, entity_ids=[jo], link_roles=participant) == [
            "tsk_elrprefilter01"
        ]
        assert _nearest(engine, mine, entity_ids=[jo, sam], link_roles=participant) == [
            "cmsg_elrprefilter01",
            "tsk_elrprefilter01",
        ]
        assert _nearest(engine, mine, entity_ids=[jo], link_roles=[*participant, "mention"]) == [
            "tsk_elrprefilter01",
            "tsk_elrprefilter02",
        ]
        assert _nearest(engine, mine, entity_ids=[jo], link_roles=["mention"]) == [
            "tsk_elrprefilter02"
        ]
        # Principal isolation: another Principal's entity and link admit nothing here.
        assert _nearest(engine, mine, entity_ids=[stranger], link_roles=participant) == []
        # ... and its own search sees its own link only through its own chunks (none).
        assert _nearest(engine, theirs, entity_ids=[stranger], link_roles=participant) == []
        # An empty role list or entity list matches nothing rather than everything.
        assert _nearest(engine, mine, entity_ids=[jo], link_roles=[]) == []
        assert _nearest(engine, mine, entity_ids=[], link_roles=participant) == []
    finally:
        engine.dispose()


# --- the service ------------------------------------------------------------------------


@dataclass
class Service:
    engine: Engine
    audit_engine: Engine
    mine: str
    model: FakeModel

    def service(self) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            communications_enabled=True,
            local_model=self.model,
            local_model_embed_model=MODEL,
            semantic_index=index_reader(self.engine),
            # Served, so the constraint kind is admitted by grant, not by build.
            constraint_management_unit_of_work=lambda: SqlAlchemyConstraintManagementUnitOfWork(
                self.engine
            ),
        )

    def call(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        grants: frozenset[tuple[Capability, Purpose | None]] | None = None,
    ) -> ResponseEnvelope:
        principal = Principal(self.mine, PrincipalKind.OPERATOR, authenticated=True)
        metadata, command = normalize(name, document(Capability(name), self.mine, payload))
        service = self.service()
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
def world(disposable_database: str) -> Iterator[Service]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    try:
        yield Service(engine, audit_engine, _principal(engine), FakeModel())
    finally:
        engine.dispose()
        audit_engine.dispose()


def test_semantic_search_keeps_only_sources_linked_in_the_named_roles(
    world: Service,
) -> None:
    crane = seed_task(world.engine, world.mine, "Order the tower crane", "Lead time six weeks")
    fence = seed_task(world.engine, world.mine, "Temporary fence", "Along the north road")
    sweeper(world.engine, world.model).sweep(world.mine)
    jo = _entity(world.engine, world.mine, "Jo Sample")
    _link(world.engine, world.mine, K.TASK, fence, jo, "responsible", "name_exact")
    _link(world.engine, world.mine, K.TASK, crane, jo, "mention", "name_exact")
    query = "Order the tower crane\n\nLead time six weeks"

    plain = world.ok(SEARCH, {"query": query, "source_kinds": ["task", "entity"]})
    assert [hit["source_id"] for hit in plain["hits"]] == [crane, fence]
    assert "entity_filter" not in plain

    filtered = world.ok(
        SEARCH, {"query": query, "source_kinds": ["task", "entity"], "entity_ids": [jo]}
    )
    assert [hit["source_id"] for hit in filtered["hits"]] == [fence]
    assert filtered["searched_kinds"] == ["task"]
    # Admission first: `entity` is not served by this composition, so it says so; a
    # served kind that carries no links would say `not_linkable` (unit tests).
    assert filtered["excluded_kinds"] == [{"source_kind": "entity", "reason": "not_served"}]
    assert "mention" not in filtered["entity_filter"]["link_roles"]

    with_mentions = world.ok(
        SEARCH,
        {
            "query": query,
            "source_kinds": ["task"],
            "entity_ids": [jo],
            "link_roles": ["responsible", "mention"],
        },
    )
    assert [hit["source_id"] for hit in with_mentions["hits"]] == [crane, fence]


def _read_world(world: Service) -> dict[str, str]:
    """Jo linked as sender of a mail, attendee of a Meeting, member of a standup
    item (no time) and mentioned in a task; Sam only on the mail."""
    engine, mine = world.engine, world.mine
    jo = _entity(engine, mine, "Jo Sample")
    sam = _entity(engine, mine, "Sam Example")
    mail = MailWorld(engine, principal_id=mine, tag="elrread").message(
        1,
        subject="Synthetic   crane\nschedule " + "x" * 200,
        text="Synthetic body never shown.",
        when=datetime(2026, 11, 20, tzinfo=UTC),
    )
    meeting = _meeting(engine, mine, "Synthetic weekly sync")
    _chunk(engine, mine, K.COMMUNICATION_MESSAGE, mail, when=datetime(2026, 11, 20, tzinfo=UTC))
    _chunk(engine, mine, K.MEETING, meeting, when=datetime(2026, 12, 4, tzinfo=UTC))
    _chunk(engine, mine, K.STANDUP_ITEM, "synthetic-standup:K-1")
    _chunk(engine, mine, K.TASK, "tsk_elrreadtask01", when=datetime(2026, 12, 6, tzinfo=UTC))
    _link(engine, mine, K.COMMUNICATION_MESSAGE, mail, jo, "sender")
    _link(engine, mine, K.COMMUNICATION_MESSAGE, mail, sam, "recipient")
    _link(engine, mine, K.MEETING, meeting, jo, "attendee")
    _link(engine, mine, K.MEETING, meeting, jo, "organizer")
    _link(engine, mine, K.STANDUP_ITEM, "synthetic-standup:K-1", jo, "member", "name_exact")
    _link(engine, mine, K.TASK, "tsk_elrreadtask01", jo, "mention", "alias_exact")
    return {"jo": jo, "sam": sam, "mail": mail, "meeting": meeting}


def test_the_read_answers_the_entity_counts_and_newest_first_links(world: Service) -> None:
    seeded = _read_world(world)
    result = world.ok(READ, {"entity_id": seeded["jo"]})

    assert result["entity"] == {
        "entity_id": seeded["jo"],
        "display_name": "Jo Sample",
        "entity_type": "person",
        "status": "active",
    }
    assert result["counts"] == {
        "total": 4,
        "by_role": {"sender": 1, "attendee": 1, "organizer": 1, "member": 1},
        "by_source_kind": {"communication_message": 1, "meeting": 2, "standup_item": 1},
    }
    links = result["links"]
    assert [(link["source_kind"], link["role"]) for link in links] == [
        ("meeting", "attendee"),
        ("meeting", "organizer"),
        ("communication_message", "sender"),
        ("standup_item", "member"),  # no item time: after every dated source
    ]
    assert links[0]["label"] == "Synthetic weekly sync"
    assert links[0]["item_time"].startswith("2026-12-04")
    label = links[2]["label"]
    assert label.startswith("Synthetic crane schedule x")
    assert len(label) == 120 and label.endswith("…")
    assert "label" not in links[3]
    assert links[3]["item_time"] is None
    assert all("body" not in str(link) for link in links)
    assert result["next_cursor"] is None

    with world.audit_engine.begin() as connection:
        audited = connection.execute(
            select(audit_events.c.capability, audit_events.c.purpose).where(
                audit_events.c.capability == READ
            )
        ).all()
    assert [(row.capability, row.purpose) for row in audited] == [(READ, "entity_read")]


def test_mentions_are_read_only_when_named(world: Service) -> None:
    seeded = _read_world(world)
    result = world.ok(READ, {"entity_id": seeded["jo"], "roles": ["mention"]})
    assert [link["source_id"] for link in result["links"]] == ["tsk_elrreadtask01"]
    assert result["links"][0]["method"] == "alias_exact"
    assert "label" not in result["links"][0]
    assert result["counts"]["by_role"] == {"mention": 1}


def test_pages_walk_the_whole_order_once_by_cursor(world: Service) -> None:
    seeded = _read_world(world)
    roles = ["sender", "attendee", "organizer", "member", "mention"]
    full = world.ok(READ, {"entity_id": seeded["jo"], "roles": roles, "limit": 100})
    seen: list[tuple[str, str, str]] = []
    cursor: str | None = None
    for _ in range(10):
        payload: dict[str, Any] = {"entity_id": seeded["jo"], "roles": roles, "limit": 2}
        if cursor is not None:
            payload["cursor"] = cursor
        page = world.ok(READ, payload)
        seen += [(lk["source_kind"], lk["source_id"], lk["role"]) for lk in page["links"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [(lk["source_kind"], lk["source_id"], lk["role"]) for lk in full["links"]]
    assert len(seen) == 5
    # A cursor of another filter is refused.
    first = world.ok(READ, {"entity_id": seeded["jo"], "roles": roles, "limit": 1})
    envelope = world.call(
        READ, {"entity_id": seeded["jo"], "limit": 1, "cursor": first["next_cursor"]}
    )
    assert envelope.error is not None
    assert envelope.to_canonical_dict()["error"]["code"] == "invalid_request"


def test_a_source_kind_filter_narrows_rows_and_counts(world: Service) -> None:
    seeded = _read_world(world)
    result = world.ok(READ, {"entity_id": seeded["jo"], "source_kind": "meeting"})
    assert {link["source_kind"] for link in result["links"]} == {"meeting"}
    assert result["counts"]["total"] == 2


def _grant(capability: Capability) -> tuple[Capability, Purpose]:
    return (capability, min(permitted_purposes(capability), key=lambda purpose: purpose.value))


def test_a_remote_caller_reads_only_the_kinds_it_holds_a_read_on(world: Service) -> None:
    """Rows, counts and labels all come from the admitted kinds: a remote caller
    without the mail and constraint reads sees none of those links, not even
    counted, and is told why."""
    seeded = _read_world(world)
    _link(
        world.engine,
        world.mine,
        K.CONSTRAINT,
        "con_elrreadcon0001",
        seeded["jo"],
        "responsible",
        "name_exact",
    )
    read = _grant(Capability.KNOWLEDGE_ENTITY_LINKS_READ)

    local = world.ok(READ, {"entity_id": seeded["jo"]})
    assert local["counts"]["by_source_kind"]["constraint"] == 1
    assert local["counts"]["by_source_kind"]["communication_message"] == 1

    bare = world.ok(READ, {"entity_id": seeded["jo"]}, grants=frozenset({read}))
    assert bare["links"] == []
    assert bare["counts"] == {"total": 0, "by_role": {}, "by_source_kind": {}}
    reasons = {entry["source_kind"]: entry["reason"] for entry in bare["excluded_kinds"]}
    assert reasons["communication_message"] == "not_granted"
    assert reasons["constraint"] == "not_granted"
    assert reasons["meeting"] == "not_granted"

    meetings_only = world.ok(
        READ,
        {"entity_id": seeded["jo"]},
        grants=frozenset({read, _grant(Capability.MEETINGS_READ)}),
    )
    assert {link["source_kind"] for link in meetings_only["links"]} == {"meeting"}
    assert all(link["label"] == "Synthetic weekly sync" for link in meetings_only["links"])
    assert meetings_only["counts"] == {
        "total": 2,
        "by_role": {"attendee": 1, "organizer": 1},
        "by_source_kind": {"meeting": 2},
    }
    assert seeded["mail"] not in str(meetings_only)
    assert "con_elrreadcon0001" not in str(meetings_only)
    reasons = {entry["source_kind"]: entry["reason"] for entry in meetings_only["excluded_kinds"]}
    assert "meeting" not in reasons
    assert reasons["communication_message"] == reasons["constraint"] == "not_granted"

    # A kind filter the caller holds no read on reads nothing at all.
    narrowed = world.ok(
        READ,
        {"entity_id": seeded["jo"], "source_kind": "communication_message"},
        grants=frozenset({read, _grant(Capability.MEETINGS_READ)}),
    )
    assert narrowed["links"] == [] and narrowed["counts"]["total"] == 0
    assert narrowed["excluded_kinds"] == [
        {"source_kind": "communication_message", "reason": "not_granted"}
    ]

    with_mail = world.ok(
        READ,
        {"entity_id": seeded["jo"]},
        grants=frozenset(
            {read, _grant(Capability.MEETINGS_READ), _grant(Capability.COMMUNICATIONS_READ)}
        ),
    )
    assert {link["source_kind"] for link in with_mail["links"]} == {
        "meeting",
        "communication_message",
    }
    assert with_mail["counts"]["by_source_kind"] == {"communication_message": 1, "meeting": 2}


def test_an_entity_of_another_principal_is_not_found(world: Service) -> None:
    _read_world(world)
    theirs = _principal(world.engine)
    stranger = _entity(world.engine, theirs, "Jo Sample")
    _link(world.engine, theirs, K.TASK, "tsk_elrreadother01", stranger, "member", "name_exact")
    for entity_id in (stranger, issue_identifier(IdKind.ENTITY)):
        envelope = world.call(READ, {"entity_id": entity_id})
        assert envelope.error is not None
        assert envelope.to_canonical_dict()["error"]["code"] == "not_found"


def test_a_remote_caller_without_the_grant_is_refused(world: Service) -> None:
    seeded = _read_world(world)
    envelope = world.call(
        READ,
        {"entity_id": seeded["jo"]},
        grants=frozenset({(Capability.MEETINGS_READ, Purpose.MEETING_READ)}),
    )
    assert envelope.error is not None
    assert envelope.error.code.value in {"unsupported", "denied"}


def test_newest_first_breaks_time_ties_by_kind_source_and_role(world: Service) -> None:
    engine, mine = world.engine, world.mine
    jo = _entity(engine, mine, "Jo Sample")
    when = datetime(2026, 12, 1, tzinfo=UTC)
    for n in range(3):
        _chunk(engine, mine, K.TASK, f"tsk_elrtie{n:07d}", when=when + timedelta(seconds=n % 2))
        _link(engine, mine, K.TASK, f"tsk_elrtie{n:07d}", jo, "member", "name_exact")
    result = world.ok(READ, {"entity_id": jo})
    assert [link["source_id"] for link in result["links"]] == [
        "tsk_elrtie0000001",
        "tsk_elrtie0000000",
        "tsk_elrtie0000002",
    ]


def test_a_withheld_assertion_link_is_read_locally_and_never_remotely(
    disposable_database: str,
) -> None:
    """A link to a `withheld_remote` Knowledge Assertion (restricted evidence linked
    after it was made) is a row and a count locally, and neither remotely."""
    runtime = KnowledgeRuntime(disposable_database)
    try:
        principal = new_principal()
        engine = runtime.engine
        visible = runtime.create(principal, "elr2-visible", value="Synthetic crane lift north")
        withheld = runtime.create(principal, "elr2-withheld", value="Synthetic crane lift south")
        profile = seed_profile(engine, principal, origin_system="outlook_mail", key="elr2")
        evidence = seed_external(
            engine, principal, profile, object_id="elr2-object", classification="restricted_local"
        )
        link(engine, principal, withheld, evidence)
        jo = _entity(engine, principal, "Jo Sample")
        for assertion in (visible, withheld):
            _link(engine, principal, K.KNOWLEDGE_ASSERTION, assertion["assertion_id"], jo, "member")
        audit = SqlAlchemyAuditSink(runtime.audit_engine)
        service = ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(
                engine,
                audit=audit,
                relationship_memory_enabled=True,
                relationship_intelligence_enabled=True,
            ),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            relationship_intelligence_enabled=True,
            relationship_memory_enabled=True,
            knowledge_assertions_enabled=True,
        )
        principal_ref = Principal(principal, PrincipalKind.OPERATOR, authenticated=True)

        def read(**remote: Any) -> dict[str, Any]:  # noqa: ANN401
            metadata, command = normalize(
                READ, document(Capability(READ), principal, {"entity_id": jo})
            )
            envelope = service.invoke(metadata, command, principal=principal_ref, **remote)
            assert envelope.error is None, envelope.error
            result = envelope.to_canonical_dict()["result"]
            assert isinstance(result, dict)
            return result

        local = read()
        assert {lk["source_id"] for lk in local["links"]} == {
            visible["assertion_id"],
            withheld["assertion_id"],
        }
        assert local["counts"]["total"] == 2

        remote = read(
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=frozenset(
                {
                    _grant(Capability.KNOWLEDGE_ENTITY_LINKS_READ),
                    _grant(Capability.KNOWLEDGE_ASSERTIONS_READ),
                }
            ),
            authenticated_client_id=CLIENT,
        )
        assert [lk["source_id"] for lk in remote["links"]] == [visible["assertion_id"]]
        assert remote["counts"] == {
            "total": 1,
            "by_role": {"member": 1},
            "by_source_kind": {"knowledge_assertion": 1},
        }
        assert withheld["assertion_id"] not in str(remote)
    finally:
        runtime.close()
