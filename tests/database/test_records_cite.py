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
* `MY_PA_CITATION_ENFORCEMENT` on a connected client's `meetings.update` notes:
  `warn` writes and warns, `refuse` is an `invalid_request` problem naming
  `bare_record_id` and writes no row at all, `off` neither scans nor warns; a
  local caller is never scanned (corrective cycle 1, L1 and M3);
* a citation lookup failing in SQL answers the read uncited (L4: the lookup's
  savepoint keeps the transaction usable);
* a message whose time basis is not `sent` cites its stored time (L5).

Every identifier, name, address and text here is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
from types import MappingProxyType
from typing import Any, Final

import pytest
from sqlalchemy import Connection, Engine, func, insert, select, text, update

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
from my_pa.infrastructure.persistence import citations as citation_lookup
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.citations import _fact, _in_words
from my_pa.infrastructure.persistence.tables import (
    METADATA,
    audit_events,
    entities,
    entity_communication_methods,
    meeting_attendees,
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
        "Email from Jo Sample sent at 10:45 AM on 12/03/2026 with subject Steel | shop [drawings]"
    )
    assert by_id[seeded["meeting"]]["citation"] == (
        "Notes from the meeting Synthetic OAC at 8:00 AM on 12/04/2026"
    )
    assert by_id[seeded["task"]]["citation"] == ("Task Send the synthetic RFI log")
    assert by_id[seeded["jo"]]["citation"] == "Person Jo Sample"
    # Another Principal's, a missing and an internal-only id: the same neutral answer.
    for record_id in (foreign, missing, internal):
        assert by_id[record_id] == {
            "record_id": record_id,
            "citation": None,
            "citation_tag": None,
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
    assert first["citation"] == "Task Send the synthetic RFI log"
    assert second == {
        "record_id": seeded["meeting"],
        "citation": None,
        "citation_tag": None,
        "status": "unavailable",
    }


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
    assert task["citation"] == "Task Send the synthetic RFI log"
    meeting = world.ok("meetings.read", {"meeting_id": seeded["meeting"]})
    assert (
        f"[{seeded['meeting']} | Notes from the meeting Synthetic OAC at 8:00 AM on 12/04/2026]"
        in str(meeting)
    )


#: A connected client's grants for the enforcement tests (corrective cycle 1, L1:
#: only a remote client's submission is scanned).
WRITER: Final = frozenset(
    _grant(capability)
    for capability in (Capability.MEETINGS_UPDATE, Capability.MEETINGS_READ, Capability.TASKS_READ)
)


def _notes(world: World, meeting_id: str, text: str, **kwargs: Any) -> ResponseEnvelope:  # noqa: ANN401
    with world.engine.connect() as connection:
        version = connection.execute(
            select(meetings.c.version).where(meetings.c.meeting_id == meeting_id)
        ).scalar_one()
    return world.call(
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


def _result(envelope: ResponseEnvelope) -> dict[str, Any]:
    assert envelope.error is None, envelope.error
    result = envelope.to_canonical_dict()["result"]
    assert isinstance(result, dict)
    return result


def _row_counts(engine: Engine) -> dict[str, int]:
    """Every table's row count but the audit trail's (a refusal is audited)."""
    with engine.connect() as connection:
        return {
            table.name: connection.execute(select(func.count()).select_from(table)).scalar_one()
            for table in METADATA.tables.values()
            if table.name != audit_events.name
        }


def test_enforcement_warns_by_default_refuses_when_set_and_is_off_when_off(world: World) -> None:
    seeded = _seed(world)
    task = seeded["task"]
    cited_task = f"[{task} | Task Send the synthetic RFI log]"
    meeting = seeded["meeting"]

    # A citation is not a bare id: accepted without a warning.
    clean = _result(_notes(world, meeting, f"Follow up on {cited_task}.", grants=WRITER))
    assert "citation_warning" not in clean

    warned = _result(_notes(world, meeting, f"Follow up on {task}.", grants=WRITER))
    assert warned["citation_warning"] == {
        "code": "bare_record_id",
        "bare_record_ids": [{"record_id": task, "citation_tag": cited_task}],
        "truncated": False,
    }

    # M3: `refuse` is an `invalid_request` problem and writes no row at all --
    # no note version, record event, idempotency receipt or Meeting change.
    before = _row_counts(world.engine)
    refused = _notes(
        world,
        meeting,
        f"Again {task}.",
        grants=WRITER,
        enforcement=CitationEnforcement.REFUSE,
    )
    assert refused.result is None and refused.error is not None
    problem = refused.error.model_dump(mode="json")
    assert problem["code"] == "invalid_request"
    assert problem["safe_details"] == ["bare_record_id"]
    assert problem["bare_record_ids"] == [{"record_id": task, "citation_tag": cited_task}]
    assert _row_counts(world.engine) == before

    off = _result(
        _notes(world, meeting, f"Off {task}.", grants=WRITER, enforcement=CitationEnforcement.OFF)
    )
    assert "citation_warning" not in off
    assert find_bare_ids(f"Off {task}.") == (task,)


def test_a_local_submission_is_never_scanned(world: World) -> None:
    """L1: the operator CLI and the local web gateway are not connected clients."""
    seeded = _seed(world)
    local = _result(
        _notes(
            world,
            seeded["meeting"],
            f"Local {seeded['task']}.",
            enforcement=CitationEnforcement.REFUSE,
        )
    )
    assert "citation_warning" not in local


def test_a_failed_lookup_answers_the_read_uncited(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L4: a lookup that fails in SQL answers uncited and leaves the transaction usable."""
    seeded = _seed(world)

    def broken(connection: Connection, context: object, ids: list[str]) -> dict[str, Any]:
        connection.execute(text("SELECT no_such_column FROM no_such_table"))
        return {}

    monkeypatch.setattr(
        citation_lookup,
        "LOADERS",
        MappingProxyType({**citation_lookup.LOADERS, IdKind.TASK: broken}),
    )
    result = world.ok("tasks.read", {"task_id": seeded["task"]})
    assert result["task"]["task_id"] == seeded["task"]
    assert "citation" not in result["task"]

    # A write scanned under `warn` resolves its offending ids *before* it
    # writes: without the savepoint the aborted transaction would fail the
    # write itself. It is written, and the offending id is listed uncited.
    def version() -> int:
        with world.engine.connect() as connection:
            return int(
                connection.execute(
                    select(meetings.c.version).where(meetings.c.meeting_id == seeded["meeting"])
                ).scalar_one()
            )

    before = version()
    warned = _result(_notes(world, seeded["meeting"], f"See {seeded['task']}.", grants=WRITER))
    assert warned["citation_warning"]["bare_record_ids"] == [
        {"record_id": seeded["task"], "citation_tag": None}
    ]
    assert version() == before + 1


def _attendee(
    world: World, meeting: str, name: str | None, address: str, *, owner: str | None = None
) -> None:
    with world.engine.begin() as connection:
        connection.execute(
            insert(meeting_attendees).values(
                attendee_id=issue_identifier(IdKind.MEETING_ATTENDEE),
                principal_id=owner or world.mine,
                meeting_id=meeting,
                display_name=name,
                email_normalized=address,
                added_at=NOW,
            )
        )


def _contact(
    world: World, name: str, address: str, *, state: str = "active", owner: str | None = None
) -> str:
    entity = _entity(world.engine, owner or world.mine, name)
    with world.engine.begin() as connection:
        connection.execute(
            insert(entity_communication_methods).values(
                communication_method_id=issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD),
                entity_id=entity,
                principal_id=owner or world.mine,
                method_type_code="email",
                usage_context_code="office",
                normalized_value=address,
                display_value=address,
                state=state,
            )
        )
    return entity


def test_a_sender_has_the_one_name_that_my_pa_knows_else_the_address(world: World) -> None:
    address = "jo@example.invalid"
    mail = MailWorld(world.engine, principal_id=world.mine, tag="named").message(
        1,
        subject="Crane",
        text="Synthetic body.",
        when=datetime(2026, 12, 3, 15, 45, tzinfo=UTC),
        participants=(("from", address),),
        time_basis="received",
    )
    meeting, other = (_meeting(world.engine, world.mine, one) for one in ("A", "B"))

    def sender() -> str:
        (one,) = world.ok(CITE, {"record_ids": [mail]})["citations"]
        assert one["citation_tag"] == f"[{mail} | {one['citation']}]"
        said = str(one["citation"]).removeprefix("Email from ")
        name, rest = said.split(" at ", 1)
        assert rest == "10:45 AM on 12/03/2026 with subject Crane"
        return name

    # An address that stands where a name should be is no name.
    _attendee(world, meeting, address, address)
    assert sender() == address
    _attendee(world, other, "Jo From The Meeting", address)
    assert sender() == "Jo From The Meeting"
    _attendee(world, _meeting(world.engine, world.mine, "C"), "Somebody Else", address)
    assert sender() == address  # two names: nobody knows which
    _contact(world, "Jo Sample", address)
    assert sender() == "Jo Sample"  # the contact counts more than a meeting's word
    _contact(world, "Jo Double", address)
    assert sender() == address


def test_a_stored_prep_keeps_its_tags_and_comes_with_a_text_to_show(world: World) -> None:
    seeded = _seed(world)
    task, meeting = seeded["task"], seeded["meeting"]
    current = world.ok("meetings.read", {"meeting_id": meeting})["meeting"]["version"]
    stored = f"# Prep\n\nOpen: [{task} | task_An older title].\n"
    world.ok(
        "meetings.update",
        {
            "meeting_id": meeting,
            "expected_version": current,
            "prep_markdown": stored,
            "idempotency_key": "prep-reading-0001",
        },
    )
    grants = frozenset({_grant(Capability.MEETINGS_READ), _grant(Capability.TASKS_READ)})
    prep = world.ok("meetings.read", {"meeting_id": meeting}, grants=grants)["meeting"]["prep"]
    assert prep["body_markdown"] == stored
    # The record as it is now, not the title that the tag remembers.
    assert prep["body_for_reading"] == "# Prep\n\nOpen: [Task Send the synthetic RFI log].\n"
    # A reader who may not read the task is told what the tag itself says, and no more.
    grants = frozenset({_grant(Capability.MEETINGS_READ)})
    prep = world.ok("meetings.read", {"meeting_id": meeting}, grants=grants)["meeting"]["prep"]
    assert prep["body_for_reading"] == "# Prep\n\nOpen: [Task An older title].\n"


def test_a_received_time_is_said_as_the_time_of_the_email(world: World) -> None:
    received = MailWorld(world.engine, principal_id=world.mine, tag="recv").message(
        1,
        subject="Synthetic received",
        text="Synthetic body.",
        # 2026-12-03 15:45 UTC is 10:45 Eastern (EST).
        when=datetime(2026, 12, 3, 15, 45, tzinfo=UTC),
        participants=(("from", "jo@example.invalid"),),
        time_basis="received",
    )
    result = world.ok(CITE, {"record_ids": [received]})
    assert result["citations"][0]["citation"] == (
        "Email from jo@example.invalid at 10:45 AM on 12/03/2026 with subject Synthetic received"
    )


def _mails(world: World) -> Callable[..., str]:
    """A maker of mails of the owner, one after the other."""
    mails, number = MailWorld(world.engine, principal_id=world.mine, tag="named"), count(1)

    def mail(address: str, *senders: str, basis: str = "received") -> str:
        return mails.message(
            next(number),
            subject="S",
            text="Synthetic body.",
            when=datetime(2026, 12, 3, 15, 45, tzinfo=UTC),
            participants=(("from", address), *(("sender", one) for one in senders)),
            time_basis=basis,
        )

    return mail


def _sender(world: World, mail: str) -> str:
    (one,) = world.ok(CITE, {"record_ids": [mail]})["citations"]
    return str(one["citation"]).removeprefix("Email from ").split(" at ", 1)[0]


def _link(world: World, mail: str, entity: str) -> None:
    with world.engine.begin() as connection:
        connection.execute(
            insert(source_entity_links).values(
                principal_id=world.mine,
                source_kind="communication_message",
                source_id=mail,
                entity_id=entity,
                role="sender",
                method="email_exact",
                created_at=NOW,
            )
        )


def _set(world: World, entity: str, **values: object) -> None:
    with world.engine.begin() as connection:
        connection.execute(update(entities).where(entities.c.entity_id == entity).values(**values))


def test_the_sender_is_the_one_of_the_from_line(world: World) -> None:
    """A mail sent on behalf of a shared mailbox has two sender links, in no order."""
    box, clerk = "box@example.invalid", "clerk@example.invalid"
    mail = _mails(world)(box, clerk)
    _link(world, mail, _contact(world, "Clerk Example", clerk))
    # Only the Sender line is known: that is not who the From line names.
    assert _sender(world, mail) == box
    shared = _contact(world, "Site Office", box)
    _link(world, mail, shared)
    assert _sender(world, mail) == "Site Office"
    # A merged contact has the name of the one it was merged into, also through two steps.
    last, middle = (_entity(world.engine, world.mine, one) for one in ("Tower Office", "Middle"))
    _set(world, middle, status="merged_redirect", superseded_by_entity_id=last)
    _set(world, shared, status="merged_redirect", superseded_by_entity_id=middle)
    assert _sender(world, mail) == "Tower Office"


def test_a_link_names_the_sender_when_no_contact_has_the_address(world: World) -> None:
    mail = _mails(world)("old@example.invalid")
    old = _entity(world.engine, world.mine, "Old Name")
    _link(world, mail, old)
    assert _sender(world, mail) == "Old Name"
    now = _entity(world.engine, world.mine, "New Name")
    _set(world, old, status="merged_redirect", superseded_by_entity_id=now)
    assert _sender(world, mail) == "New Name"
    _link(world, mail, _entity(world.engine, world.mine, "Second Name"))
    assert _sender(world, mail) == "old@example.invalid"


def test_only_a_present_contact_of_the_owner_gives_a_name(world: World) -> None:
    other = _principal(world.engine)
    theirs = _meeting(world.engine, other, "Theirs")
    _contact(world, "Foreign Contact", "foreign@example.invalid", owner=other)
    _attendee(world, theirs, "Foreign Attendee", "guest@example.invalid", owner=other)
    _contact(world, "Retired Address", "retired@example.invalid", state="retired")
    _set(world, _contact(world, "Gone", "gone@example.invalid"), status="inactive")
    mail = _mails(world)
    for name in ("foreign", "guest", "retired", "gone"):
        address = f"{name}@example.invalid"
        assert _sender(world, mail(address)) == address


def test_contacts_that_disagree_are_not_settled_by_a_meeting(world: World) -> None:
    address = "both@example.invalid"
    _contact(world, "One", address)
    _contact(world, "Two", address)
    _attendee(world, _meeting(world.engine, world.mine, "A"), "Three", address)
    assert _sender(world, _mails(world)(address)) == address


def test_a_time_of_unknown_meaning_is_not_called_received(world: World) -> None:
    mail = _mails(world)
    mails = [mail("jo@example.invalid", basis=one) for one in ("selected_fallback", "sent")]
    said = [one["citation"] for one in world.ok(CITE, {"record_ids": mails})["citations"]]
    assert said == [
        "Email from jo@example.invalid dated 12/03/2026 with subject S",
        "Email from jo@example.invalid sent at 10:45 AM on 12/03/2026 with subject S",
    ]


def test_a_recorded_fact_is_said_in_words_and_new_york_time() -> None:
    assert _in_words("project.critical_date") == "project critical date"
    # 02:30 UTC is the evening before in New York.
    assert _fact(None, datetime(2026, 12, 31, 2, 30, tzinfo=UTC)) == "9:30 PM on 12/30/2026"
    assert _fact("on_hold", None) == "on hold"
    assert _fact("Prefers a_b.pdf", None) == "Prefers a_b.pdf" and _fact(None, None) == ""


def test_a_refusal_lists_a_title_full_of_brackets(world: World) -> None:
    task = seed_task(world.engine, world.mine, "[" * 300)
    meeting = _meeting(world.engine, world.mine, "M")
    answer = _notes(
        world, meeting, f"see {task}", grants=WRITER, enforcement=CitationEnforcement.REFUSE
    )
    assert answer.error is not None and answer.error.code.value == "invalid_request"
    (listed,) = answer.error.bare_record_ids or ()
    assert listed.citation_tag is not None and len(listed.citation_tag) <= 512
