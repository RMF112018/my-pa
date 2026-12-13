"""WP-MPL: mail project links against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database can
show: that one pass links mail by every deterministic method (number token in the
subject or the stored text, title-rule signal, participant, conversation agreement)
with PostgreSQL applying the token boundary exactly as the pure rules do; that a
second pass writes nothing and a deleted table is rebuilt identically; that the
title-rule and participant subset equals what the Constraint signal consumers read
(`linked_messages`); that a dismissed signal's link goes on the next pass; that
another Principal is never read or written; that a chunk's `project_id` follows
only one Project of the strongest deterministic tier, in place, without changing
its version or vector; that the Project filter of `nearest` finds mail on any of
its Projects under the strongest-tier rule (`filter_projects`, pinned here), with
participant-only mail never found (a hint); that a suggested-tier row is neither touched nor
projected; that the stored cursor lets a new pass object continue a sweep to its
tail; that a failing range is skipped without stopping the later ones and retried
by the next sweep; and that `update` returns the rows it really changed.

Every identifier, address, number, subject and body here is invented.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Row

from my_pa.application.mail_project_links import (
    MailProjectLinkPass,
    MailProjectLinkSettings,
    MailProjectLinkStore,
)
from my_pa.bootstrap.mail_project_links import mail_project_link_sessions
from my_pa.domain.relationship.entity import Entity, EntityStatus, EntityType
from my_pa.domain.relationship.normalization import normalize_name
from my_pa.domain.search.mail_project_links import (
    RULES_VERSION,
    Link,
    MessageFact,
    chunk_project,
    filter_projects,
)
from my_pa.domain.search.semantic_sources import Chunk, SemanticSourceKind, SourceDocument
from my_pa.infrastructure.persistence.constraint_signals import (
    linked_messages,
    semantic_self_addresses,
)
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.mail_project_links import SqlMailProjectLinkStore
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    communication_project_link_cursors,
    communication_project_links,
    embedding_chunks,
    entity_communication_methods,
    entity_project_participations,
    project_entity_links,
    projects,
)
from tests.database.communications_search_world import World
from tests.database.test_constraint_persistence_adapter import (
    PRINCIPAL_A,
    PRINCIPAL_B,
    PROJECT_A,
    PROJECT_B,
    _seed_project,
)
from tests.database.test_constraint_signals import _decide, _seed, _signals, _sweeper

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
PROJECT_C: Final = "prj_mailprojlinkcccc03"
NUMBER_A: Final = "N302602"
NUMBER_C: Final = "N30260"
MODEL: Final = "vec:test"
PARTNER: Final = "ent_mplpartner0001aaaa"
OWNER: Final = "ent_mplowner00002aaaa"
PROJECT_ENTITIES: Final = {PROJECT_A: "ent_mplproj0001aaaa", PROJECT_C: "ent_mplproj0003cccc"}
PARTNER_MAIL: Final = "partner@example.invalid"
OWNER_MAIL: Final = "owner@example.invalid"
links = communication_project_links


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[MailProjectLinkStore]]:
    @contextmanager
    def session() -> Iterator[MailProjectLinkStore]:
        with engine.begin() as connection:
            yield SqlMailProjectLinkStore(connection)

    return session


def _pass(
    engine: Engine, *, max_messages: int = 10_000, range_size: int = 500, at: datetime = NOW
) -> MailProjectLinkPass:
    return MailProjectLinkPass(
        sessions=_sessions(engine),
        settings=MailProjectLinkSettings(max_messages=max_messages, range_size=range_size),
        clock=lambda: at,
    )


def _rows(engine: Engine, principal: str = PRINCIPAL_A) -> set[tuple[str, str, str]]:
    with engine.begin() as connection:
        found = connection.execute(
            select(links.c.message_id, links.c.project_id, links.c.method).where(
                links.c.principal_id == principal
            )
        ).all()
    return {(row.message_id, row.project_id, row.method) for row in found}


def _entity(entity_id: str, name: str, kind: EntityType) -> Entity:
    return Entity(
        entity_id=entity_id,
        principal_id=PRINCIPAL_A,
        entity_type=kind,
        canonical_name=normalize_name(name),
        display_name=name,
        status=EntityStatus.ACTIVE,
        created_at=NOW,
        updated_at=NOW,
        version=1,
    )


def _participates(
    connection: Connection, n: int, person: str, address: str, projects_in: tuple[str, ...]
) -> None:
    connection.execute(
        insert(entity_communication_methods).values(
            communication_method_id=f"ecmm_mplparty{n:04d}aaaa",
            entity_id=person,
            principal_id=PRINCIPAL_A,
            method_type_code="email",
            usage_context_code="generic",
            normalized_value=address.casefold(),
            display_value=address,
            state="active",
            version=1,
        )
    )
    for k, project in enumerate(projects_in):
        connection.execute(
            insert(entity_project_participations).values(
                participation_id=f"eppt_mplparty{n:04d}{k:04d}",
                principal_id=PRINCIPAL_A,
                project_entity_id=PROJECT_ENTITIES[project],
                participant_entity_id=person,
                project_display_name="Synthetic Participant",
                role_basis_code="contractual",
                stakeholder_side_code="consultant",
                stakeholder_class_code="core",
                relationship_status_code="active",
                state="active",
                version=1,
            )
        )


@pytest.fixture
def staged(migrated_engine: Engine) -> Engine:
    """Projects A (N302602) and C (N30260) of Principal A, B (N302602) of Principal B;
    title rules on A; a partner on C and the owner on both."""
    with migrated_engine.begin() as connection:
        _seed(connection)
        _seed_project(connection, PRINCIPAL_A, PROJECT_C)
        for project, number in (
            (PROJECT_A, NUMBER_A),
            (PROJECT_C, NUMBER_C),
            (PROJECT_B, NUMBER_A),
        ):
            connection.execute(
                update(projects)
                .where(projects.c.project_id == project)
                .values(project_number=number)
            )
        entities = SqlEntityRepository(connection)
        entities.create(PRINCIPAL_A, _entity(PARTNER, "Pat Partner", EntityType.PERSON))
        entities.create(PRINCIPAL_A, _entity(OWNER, "Owen Owner", EntityType.PERSON))
        for project, entity_id in PROJECT_ENTITIES.items():
            entities.create(
                PRINCIPAL_A, _entity(entity_id, f"Project {project}", EntityType.PROJECT)
            )
            connection.execute(
                pg_insert(project_entity_links)
                .values(
                    principal_id=PRINCIPAL_A,
                    project_id=project,
                    project_entity_id=entity_id,
                    linkage_state="bound",
                    created_at=NOW,
                    updated_at=NOW,
                )
                .on_conflict_do_update(
                    index_elements=["principal_id", "project_id"],
                    set_={"project_entity_id": entity_id, "linkage_state": "bound"},
                )
            )
        _participates(connection, 1, PARTNER, PARTNER_MAIL, (PROJECT_C,))
        _participates(connection, 2, OWNER, OWNER_MAIL, (PROJECT_A, PROJECT_C))
    return migrated_engine


def _mail(
    world: World,
    n: int,
    subject: str,
    text: str,
    *,
    conversation: str | None = None,
    sender: str = "alpha@example.invalid",
) -> str:
    lanes = (("sent", "verified"),) if sender == OWNER_MAIL else (("inbox", "verified"),)
    return world.message(
        n,
        subject=subject,
        text=text,
        when=datetime(2026, 11, 20, 9, n % 50, tzinfo=UTC),
        conversation=conversation,
        participants=[("from", sender)],
        lanes=lanes,
    )


@pytest.fixture
def world(staged: Engine) -> World:
    return World(staged, principal_id=PRINCIPAL_A, tag="mp")


@pytest.fixture
def mail(staged: Engine, world: World) -> dict[str, str]:
    found = {
        "owner_sent": _mail(world, 90, "Sent note", "Owner wrote this.", sender=OWNER_MAIL),
        "number": _mail(world, 1, f"RE: {NUMBER_A} pay app", "Attached."),
        "trap": _mail(world, 2, "N3026021 other job", "Not ours. AN302602 either."),
        "number_c": _mail(world, 3, f"{NUMBER_C.lower()} kickoff", "Agenda attached."),
        "body": _mail(world, 4, "Weekly", f"See job {NUMBER_C}-01 notes."),
        "both": _mail(world, 5, f"{NUMBER_A} and {NUMBER_C} coordination", "Two jobs."),
        "rule": _mail(
            world, 6, "Temp Fence Permit", "The Temp Fence Permit was filed.", conversation="cf"
        ),
        "rule_reply": _mail(world, 7, "Re: gate posts", "Posts Monday.", conversation="cf"),
        "propagated_source": _mail(world, 8, f"{NUMBER_A} RFI", "Question.", conversation="cp"),
        "propagated": _mail(world, 9, "Re: question", "Answer.", conversation="cp"),
        "conflict_a": _mail(world, 10, f"{NUMBER_A} x", "One.", conversation="cx"),
        "conflict_c": _mail(world, 11, f"{NUMBER_C} y", "Two.", conversation="cx"),
        "conflict_orphan": _mail(world, 12, "Re: hello", "Three.", conversation="cx"),
        "partner": _mail(world, 13, "Lunch plans", "Thursday.", sender=PARTNER_MAIL),
        "owner_only": _mail(world, 14, "Gate posts", "Note to self.", sender=OWNER_MAIL),
        "plain": _mail(world, 15, "Lunch", "Pizza at noon."),
    }
    _sweeper(staged).sweep(PRINCIPAL_A)  # the title rules flag the Temp Fence Permit mail
    return found


def _index(engine: Engine, message_id: str, vector: tuple[float, ...]) -> None:
    with engine.begin() as connection:
        repository = SqlChunkRepository(connection)
        [document] = repository.load_sources(
            PRINCIPAL_A, SemanticSourceKind.COMMUNICATION_MESSAGE, [message_id]
        )
        repository.replace_source(
            PRINCIPAL_A,
            SourceDocument(
                kind=document.kind,
                source_id=document.source_id,
                source_version=document.source_version,
                title="t",
                body="b",
                derived=False,
                project_id=None,  # as every chunk was indexed before WP-MPL
            ),
            [Chunk(chunk_no=0, text="t")],
            [vector],
            model=MODEL,
            chunking_version="chunks_v1",
            at=NOW,
        )


def _chunk(engine: Engine, message_id: str) -> Row[Any]:
    with engine.begin() as connection:
        return connection.execute(
            select(embedding_chunks).where(embedding_chunks.c.source_id == message_id)
        ).one()


def test_one_pass_links_by_every_method_and_a_second_writes_nothing(
    mail: dict[str, str], staged: Engine
) -> None:
    report = _pass(staged).run(PRINCIPAL_A)
    rows = _rows(staged)
    assert (mail["number"], PROJECT_A, "number_subject") in rows
    assert (mail["number_c"], PROJECT_C, "number_subject") in rows
    assert (mail["body"], PROJECT_C, "number_body") in rows
    assert (mail["rule"], PROJECT_A, "title_rule") in rows
    # The title-rule link carries along its conversation, as its consumers read it.
    assert (mail["rule_reply"], PROJECT_A, "title_rule") in rows
    assert (mail["partner"], PROJECT_C, "participant") in rows
    assert (mail["propagated"], PROJECT_A, "conversation") in rows
    linked = {row[0] for row in rows}
    assert mail["trap"] not in linked
    assert mail["plain"] not in linked
    assert mail["conflict_orphan"] not in linked
    assert mail["owner_only"] not in linked and mail["owner_sent"] not in linked
    assert report.counts["conflicted"] == 1
    assert report.counts["inserted"] == len(rows)
    assert report.counts["tokens"] == 2

    again = _pass(staged).run(PRINCIPAL_A)
    assert (again.counts["inserted"], again.counts["updated"], again.counts["deleted"]) == (0, 0, 0)
    assert _rows(staged) == rows


def test_postgres_applies_the_token_boundary_as_the_rules_do(
    mail: dict[str, str], staged: Engine
) -> None:
    with staged.begin() as connection:
        store = SqlMailProjectLinkStore(connection)
        every = store.range_ids(PRINCIPAL_A, None, 1000)
        hits = store.number_hits(PRINCIPAL_A, {"n302602": PROJECT_A, "n30260": PROJECT_C}, every)
    found = {(hit.message_id, hit.project_id, hit.method.value) for hit in hits}
    assert (mail["both"], PROJECT_A, "number_subject") in found
    assert (mail["both"], PROJECT_C, "number_subject") in found
    assert not any(hit.message_id == mail["trap"] for hit in hits)
    assert all(hit.evidence.startswith("tok:") and "302602" not in hit.evidence for hit in hits)


def test_the_rule_subset_equals_what_the_constraint_signal_consumers_read(
    mail: dict[str, str], staged: Engine
) -> None:
    _pass(staged).run(PRINCIPAL_A)
    stored = {
        (message, project)
        for message, project, method in _rows(staged)
        if method in {"title_rule", "participant"}
    }
    with staged.begin() as connection:
        addresses = semantic_self_addresses(connection, PRINCIPAL_A)
        assert addresses == (OWNER_MAIL,)
        consumers = set(
            linked_messages(
                connection,
                PRINCIPAL_A,
                [PROJECT_A, PROJECT_C],
                since=NOW - timedelta(days=3650),
                until=NOW + timedelta(days=1),
                as_of=NOW,
                exclude_addresses=addresses,
                limit=10_000,
            )
        )
    assert stored == consumers
    assert stored  # not vacuous


def test_a_dismissed_signal_removes_its_link_on_the_next_pass(
    mail: dict[str, str], staged: Engine
) -> None:
    _pass(staged).run(PRINCIPAL_A)
    assert (mail["rule"], PROJECT_A, "title_rule") in _rows(staged)
    [signal] = [row for row in _signals(staged) if row.item_ref == mail["rule"]]
    _decide(staged, signal.signal_id, "dismiss")
    report = _pass(staged).run(PRINCIPAL_A)
    rows = _rows(staged)
    assert (mail["rule"], PROJECT_A, "title_rule") not in rows
    assert (mail["rule_reply"], PROJECT_A, "title_rule") not in rows
    assert report.counts["deleted"] == 2


def test_a_deleted_table_is_rebuilt_identically(mail: dict[str, str], staged: Engine) -> None:
    _pass(staged).run(PRINCIPAL_A)
    before = _rows(staged)
    with staged.begin() as connection:
        connection.execute(delete(links))
    _pass(staged).run(PRINCIPAL_A)
    assert _rows(staged) == before


def test_another_principal_is_never_read_nor_written(mail: dict[str, str], staged: Engine) -> None:
    other = World(staged, principal_id=PRINCIPAL_B, tag="mq")
    theirs = _mail(other, 1, f"{NUMBER_A} their job", "Theirs.")
    _pass(staged).run(PRINCIPAL_A)
    assert theirs not in {row[0] for row in _rows(staged)}
    assert _rows(staged, PRINCIPAL_B) == set()
    _pass(staged).run(PRINCIPAL_B)
    assert _rows(staged, PRINCIPAL_B) == {(theirs, PROJECT_B, "number_subject")}
    assert PROJECT_B not in {row[1] for row in _rows(staged)}


def test_the_chunk_project_follows_one_strongest_tier_project_in_place(
    mail: dict[str, str], staged: Engine
) -> None:
    for name in ("number", "both", "propagated", "plain"):
        _index(staged, mail[name], (1.0, 0.0))
    before = {name: _chunk(staged, mail[name]) for name in ("number", "both", "propagated")}
    report = _pass(staged).run(PRINCIPAL_A)
    assert report.counts["chunks_updated"] == 2
    after = {name: _chunk(staged, mail[name]) for name in ("number", "both", "propagated")}
    assert after["number"].project_id == PROJECT_A
    assert after["propagated"].project_id == PROJECT_A
    assert after["both"].project_id is None  # A and C at tier 1: ambiguous, never guessed
    assert _chunk(staged, mail["plain"]).project_id is None
    for name, row in after.items():
        old = before[name]
        assert (row.source_version, row.vector, row.created_at) == (
            old.source_version,
            old.vector,
            old.created_at,
        )
    # The reader the sweep indexes from carries the same Project, so a re-index agrees.
    with staged.begin() as connection:
        repository = SqlChunkRepository(connection)
        documents = repository.load_sources(
            PRINCIPAL_A,
            SemanticSourceKind.COMMUNICATION_MESSAGE,
            [mail["number"], mail["both"], mail["propagated"]],
        )
        assert repository.message_project_coverage(PRINCIPAL_A) == (4, 2)
    assert {doc.source_id: doc.project_id for doc in documents} == {
        mail["number"]: PROJECT_A,
        mail["both"]: None,
        mail["propagated"]: PROJECT_A,
    }
    assert _pass(staged).run(PRINCIPAL_A).counts["chunks_updated"] == 0


def test_the_sql_chunk_rule_is_the_domain_rule(mail: dict[str, str], staged: Engine) -> None:
    """`message_chunk_project` agrees with `domain...chunk_project` on every message."""
    _pass(staged).run(PRINCIPAL_A)
    with staged.begin() as connection:
        rows = connection.execute(
            select(
                links.c.message_id,
                links.c.project_id,
                links.c.method,
                links.c.tier,
                links.c.evidence,
            )
        ).all()
        messages = list(
            connection.execute(
                select(communication_messages.c.message_id).where(
                    communication_messages.c.principal_id == PRINCIPAL_A
                )
            ).scalars()
        )
        repository = SqlChunkRepository(connection)
        documents = repository.load_sources(
            PRINCIPAL_A, SemanticSourceKind.COMMUNICATION_MESSAGE, messages
        )
    by_message: dict[str, list[Link]] = {}
    for row in rows:
        by_message.setdefault(row.message_id, []).append(Link(*row))
    assert documents
    for document in documents:
        assert document.project_id == chunk_project(by_message.get(document.source_id, []))


def test_the_project_filter_finds_mail_on_any_of_its_projects(
    mail: dict[str, str], staged: Engine
) -> None:
    for name, vector in (("number", (1.0, 0.0)), ("both", (0.9, 0.1)), ("plain", (0.8, 0.2))):
        _index(staged, mail[name], vector)
    _pass(staged).run(PRINCIPAL_A)

    def found(project_id: str) -> set[str]:
        with staged.begin() as connection:
            hits = SqlChunkRepository(connection).nearest(
                PRINCIPAL_A,
                (1.0, 0.0),
                model=MODEL,
                source_kinds=[SemanticSourceKind.COMMUNICATION_MESSAGE],
                project_id=project_id,
                limit=10,
            )
        return {hit.source_id for hit in hits}

    assert found(PROJECT_A) == {mail["number"], mail["both"]}
    assert found(PROJECT_C) == {mail["both"]}
    assert found(PROJECT_B) == set()


def test_a_suggested_row_is_neither_touched_nor_projected(
    mail: dict[str, str], staged: Engine
) -> None:
    _index(staged, mail["plain"], (1.0, 0.0))
    with staged.begin() as connection:
        connection.execute(
            insert(links).values(
                principal_id=PRINCIPAL_A,
                message_id=mail["plain"],
                project_id=PROJECT_C,
                method="neighbour_vote",
                tier=8,
                evidence="nn:x1",
                rules_version="suggest-v1",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    _pass(staged).run(PRINCIPAL_A)
    assert (mail["plain"], PROJECT_C, "neighbour_vote") in _rows(staged)
    assert _chunk(staged, mail["plain"]).project_id is None
    with staged.begin() as connection:
        hits = SqlChunkRepository(connection).nearest(
            PRINCIPAL_A,
            (1.0, 0.0),
            model=MODEL,
            source_kinds=[SemanticSourceKind.COMMUNICATION_MESSAGE],
            project_id=PROJECT_C,
            limit=10,
        )
    assert hits == []


def test_a_large_corpus_is_covered_across_bounded_passes(
    mail: dict[str, str], staged: Engine, world: World
) -> None:
    world.background(600, subject=f"{NUMBER_A} bulk update", text="Routine.")
    world.background(600, subject="Bulk plain", text="Routine.")
    with staged.begin() as connection:
        total = connection.execute(
            select(func.count()).where(communication_messages.c.principal_id == PRINCIPAL_A)
        ).scalar_one()
    examined = passes = 0
    while True:
        passes += 1
        # A new pass object each time, as a restarted worker builds: the stored
        # cursor, not process memory, carries the sweep to its tail.
        report = _pass(staged, max_messages=500, range_size=200).run(PRINCIPAL_A)
        assert report.error is None
        assert report.counts["messages_examined"] <= 500
        assert report.counts["ranges"] <= 3
        examined += report.counts["messages_examined"]
        if report.counts.get("sweep_completed"):
            break
        assert _cursor(staged) is not None
        assert passes < 10
    assert examined == total and passes == 3
    assert _cursor(staged) == (None, RULES_VERSION)
    bulk = {row for row in _rows(staged) if row[0] >= "cmsg_srchmp500000"}
    assert len(bulk) == 600 and {row[1:] for row in bulk} == {(PROJECT_A, "number_subject")}
    # A second sweep writes nothing; one unbounded sweep from empty writes the same rows.
    again = Counter[str]()
    while not again.get("sweep_completed"):
        again.update(_pass(staged, max_messages=500, range_size=200).run(PRINCIPAL_A).counts)
    assert (again["inserted"], again["updated"], again["deleted"]) == (0, 0, 0)
    full = _rows(staged)
    with staged.begin() as connection:
        connection.execute(delete(links))
    _pass(staged).run(PRINCIPAL_A)
    assert _rows(staged) == full


def test_nearest_sources_sees_multi_project_mail_under_each_project(
    mail: dict[str, str], staged: Engine
) -> None:
    _index(staged, mail["both"], (1.0, 0.0))
    _index(staged, mail["plain"], (1.0, 0.0))
    _pass(staged).run(PRINCIPAL_A)
    assert _chunk(staged, mail["both"]).project_id is None

    def found(project_ids: list[str]) -> set[str]:
        with staged.begin() as connection:
            scores = SqlChunkRepository(connection).nearest_sources(
                PRINCIPAL_A,
                [(1.0, 0.0)],
                model=MODEL,
                source_kinds=[SemanticSourceKind.COMMUNICATION_MESSAGE],
                project_ids=project_ids,
            )
        return {score.source_id for score in scores}

    assert found([PROJECT_A]) == {mail["both"]}
    assert found([PROJECT_C]) == {mail["both"]}
    assert found([PROJECT_B]) == set()


def test_a_participant_link_never_stamps_its_thread(
    mail: dict[str, str], staged: Engine, world: World
) -> None:
    partner = _mail(world, 41, "Site walk", "Monday.", conversation="cw", sender=PARTNER_MAIL)
    reply = _mail(world, 42, "Re: site walk", "Fine.", conversation="cw")
    _pass(staged).run(PRINCIPAL_A)
    rows = _rows(staged)
    assert (partner, PROJECT_C, "participant") in rows
    assert reply not in {row[0] for row in rows}


def test_rows_carry_the_rules_version_and_no_text(mail: dict[str, str], staged: Engine) -> None:
    _pass(staged).run(PRINCIPAL_A)
    with staged.begin() as connection:
        versions = set(connection.execute(select(links.c.rules_version).distinct()).scalars())
        evidence = list(connection.execute(select(links.c.evidence)).scalars())
        count = connection.execute(select(func.count()).select_from(links)).scalar_one()
    assert versions == {RULES_VERSION}
    assert count == len(evidence) > 0
    assert all(" " not in value and "302602" not in value for value in evidence)


def _cursor(engine: Engine) -> tuple[str | None, str] | None:
    with engine.begin() as connection:
        return SqlMailProjectLinkStore(connection).cursor(PRINCIPAL_A)


def test_a_cursor_of_another_rules_version_restarts_the_sweep(
    mail: dict[str, str], staged: Engine
) -> None:
    with staged.begin() as connection:
        SqlMailProjectLinkStore(connection).save_cursor(
            PRINCIPAL_A, "cmsg_zzzzzzzzzzzz", "mpl-v0", NOW
        )
    report = _pass(staged).run(PRINCIPAL_A)
    assert report.counts["messages_examined"] == len(mail)
    assert _cursor(staged) == (None, RULES_VERSION)
    with staged.begin() as connection:
        count = connection.execute(
            select(func.count()).select_from(communication_project_link_cursors)
        ).scalar_one()
    assert count == 1


def test_a_failing_range_is_skipped_and_retried_by_the_next_sweep(
    mail: dict[str, str], staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    ordered = sorted(mail.values())
    second = ordered[5:10]  # the second range of five
    real = SqlMailProjectLinkStore.range_messages

    def failing(
        self: SqlMailProjectLinkStore, principal_id: str, ids: Sequence[str]
    ) -> list[MessageFact]:
        if second[0] in ids:
            # A real server error inside the range's transaction.
            self._connection.execute(select(func.sqrt(-1)))
        return real(self, principal_id, ids)

    monkeypatch.setattr(SqlMailProjectLinkStore, "range_messages", failing)
    production = MailProjectLinkPass(
        sessions=mail_project_link_sessions(staged),  # the composition's error mapping
        settings=MailProjectLinkSettings(range_size=5),
        clock=lambda: NOW,
    )
    report = production.run(PRINCIPAL_A)
    assert report.counts["ranges_failed"] == 1
    assert (report.stage, report.error) == ("range", "InvalidArgumentForPowerFunction")
    assert report.counts["messages_skipped"] == 5
    assert report.counts["sweep_completed"] == 1
    linked = {row[0] for row in _rows(staged)}
    assert not linked & set(second)  # the failing range rolled back alone
    assert {m for m in linked if m > second[-1]}  # the later ranges were written

    monkeypatch.setattr(SqlMailProjectLinkStore, "range_messages", real)
    again = production.run(PRINCIPAL_A)
    assert again.error is None and "ranges_failed" not in again.counts
    assert again.counts["inserted"] > 0  # the skipped range, examined again
    full = _rows(staged)
    with staged.begin() as connection:
        connection.execute(delete(links))
    _pass(staged).run(PRINCIPAL_A)
    assert _rows(staged) == full


def test_update_returns_the_rows_it_really_changed(mail: dict[str, str], staged: Engine) -> None:
    _pass(staged).run(PRINCIPAL_A)
    with staged.begin() as connection:
        store = SqlMailProjectLinkStore(connection)
        changed = store.update(
            PRINCIPAL_A,
            [
                Link(mail["number"], PROJECT_A, "number_subject", 1, "tok:0000000000000000"),
                Link(mail["plain"], PROJECT_A, "number_subject", 1, "tok:0000000000000000"),
            ],
            RULES_VERSION,
            NOW,
        )
        assert changed == 1
        evidence = connection.execute(
            select(links.c.evidence).where(links.c.message_id == mail["number"])
        ).scalar_one()
    assert evidence == "tok:0000000000000000"


FILTER_PROJECTS: Final = tuple(f"prj_mplfilter{n:04d}aaaa" for n in range(12))


def test_the_sql_project_filter_is_the_domain_rule(mail: dict[str, str], staged: Engine) -> None:
    """`_mail_linked_to` agrees with `filter_projects`: participant links are hints."""
    shapes: dict[str, list[tuple[str, str, int]]] = {
        # Two Projects at tier 1 and a weaker participant link: the two only.
        "both": [
            (FILTER_PROJECTS[0], "number_subject", 1),
            (FILTER_PROJECTS[1], "number_subject", 1),
            (FILTER_PROJECTS[2], "participant", 3),
        ],
        # A subcontractor on all twelve: participant only, a hint.
        "plain": [(project, "participant", 3) for project in FILTER_PROJECTS],
        # Participant only, even on two Projects: still a hint.
        "partner": [(project, "participant", 3) for project in FILTER_PROJECTS[:2]],
        # A title rule beats twelve participations.
        "number": [
            *((project, "participant", 3) for project in FILTER_PROJECTS),
            (FILTER_PROJECTS[5], "title_rule", 2),
        ],
        # A suggested link never counts.
        "body": [(FILTER_PROJECTS[3], "neighbour_vote", 8)],
    }
    with staged.begin() as connection:
        for project in FILTER_PROJECTS:
            _seed_project(connection, PRINCIPAL_A, project)
        for name, rows in shapes.items():
            for project, method, tier in rows:
                connection.execute(
                    insert(links).values(
                        principal_id=PRINCIPAL_A,
                        message_id=mail[name],
                        project_id=project,
                        method=method,
                        tier=tier,
                        evidence="sig:x1",
                        rules_version="test-v1",
                        created_at=NOW,
                        updated_at=NOW,
                    )
                )
    for name in shapes:
        _index(staged, mail[name], (1.0, 0.0))

    def found(project_id: str) -> set[str]:
        with staged.begin() as connection:
            hits = SqlChunkRepository(connection).nearest(
                PRINCIPAL_A,
                (1.0, 0.0),
                model=MODEL,
                source_kinds=[SemanticSourceKind.COMMUNICATION_MESSAGE],
                project_id=project_id,
                limit=50,
            )
            sources = SqlChunkRepository(connection).nearest_sources(
                PRINCIPAL_A,
                [(1.0, 0.0)],
                model=MODEL,
                source_kinds=[SemanticSourceKind.COMMUNICATION_MESSAGE],
                project_ids=[project_id],
            )
        assert {hit.source_id for hit in hits} == {score.source_id for score in sources}
        return {hit.source_id for hit in hits}

    expected = {
        mail[name]: filter_projects(
            [Link(mail[name], project, method, tier, "sig:x1") for project, method, tier in rows]
        )
        for name, rows in shapes.items()
    }
    assert expected[mail["plain"]] == set()
    assert expected[mail["partner"]] == set()
    assert expected[mail["both"]] == set(FILTER_PROJECTS[:2])
    for project in FILTER_PROJECTS:
        assert found(project) == {m for m, admitted in expected.items() if project in admitted}
