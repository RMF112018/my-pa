"""WP-ELR-1b: constraint parties, dictionary mentions and the rule union, live.

The `database` tier, on a disposable head-migrated clone. What only a database can
show: that the constraint party loader reads `project_constraint_parties` (and
never writes it) and a party edit re-links its constraint; that the mention rule
reads the very text the vector index embeds, through the index's own readers, in
batches; that mail participants and body mentions are written by one replace and
a second pass writes nothing; that an organization name re-links only the kinds
with a name rule; the per-role coverage, the read-only dry run and the mention
sample. It never writes an entity, a party or any identity row.

Every name, address and text here is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import Final

import pytest
from sqlalchemy import Engine, func, insert, select, update

from my_pa.application.entity_links import EntityLinkPass, EntityLinkSettings, EntityLinkStore
from my_pa.bootstrap.entity_links import _dry_run, _mention_sample, _read_only, pseudonym
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_controls.constraint import (
    ConstraintLifecycleState,
    ConstraintOrigin,
    ConstraintRecordQuality,
)
from my_pa.domain.search.entity_links import LINKED_KINDS, EntityDirectory, StaleSource
from my_pa.domain.search.semantic_sources import SemanticSourceKind as Kind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore
from my_pa.infrastructure.persistence.tables import (
    embedding_chunks,
    entities,
    entity_communication_methods,
    entity_names,
    entity_person_organization_affiliations,
    project_constraint_parties,
    project_constraints,
    projects,
    source_entity_links,
    tasks,
)
from tests.database.communications_search_world import World, at

pytestmark = pytest.mark.database

P: Final = "prn_entitymentions001"
NOW: Final = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
T0: Final = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
PROJECT: Final = "prj_entitymentions01"


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[EntityLinkStore]]:
    @contextmanager
    def session() -> Iterator[EntityLinkStore]:
        with engine.begin() as connection:
            yield SqlEntityLinkStore(connection)

    return session


def _pass(engine: Engine) -> EntityLinkPass:
    return EntityLinkPass(
        sessions=_sessions(engine),
        settings=EntityLinkSettings(max_sources=2000, max_seconds=60.0),
        clock=lambda: NOW,
    )


def _entity(
    engine: Engine, name: str, *, kind: str = "person", canonical: str | None = None
) -> str:
    entity_id = issue_identifier(IdKind.ENTITY)
    with engine.begin() as connection:
        connection.execute(
            insert(entities).values(
                entity_id=entity_id,
                principal_id=P,
                entity_type=kind,
                canonical_name=name if canonical is None else canonical,
                display_name=name,
            )
        )
    return entity_id


def _typed_name(engine: Engine, entity_id: str, value: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(entity_names).values(
                entity_name_id=issue_identifier(IdKind.ENTITY_NAME),
                entity_id=entity_id,
                principal_id=P,
                name_type_code="legal",
                normalized_value=value.lower(),
                display_value=value,
            )
        )


def _chunk(engine: Engine, kind: Kind, source_id: str, version: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(embedding_chunks).values(
                principal_id=P,
                source_kind=kind.value,
                source_id=source_id,
                source_version=version,
                chunk_no=0,
                model="embed:test",
                dims=1,
                vector=b"\x00\x00\x80\x3f",
                text_digest="0" * 64,
                derived=False,
                item_time=NOW,
                chunking_version="chunks_v1",
                created_at=NOW,
            )
        )


def _constraint(engine: Engine, description: str) -> str:
    constraint_id = issue_identifier(IdKind.PROJECT_CONSTRAINT)
    with engine.begin() as connection:
        if not connection.execute(
            select(func.count()).where(projects.c.project_id == PROJECT)
        ).scalar_one():
            connection.execute(
                insert(projects).values(
                    project_id=PROJECT,
                    principal_id=P,
                    name="Synthetic project",
                    state="active",
                    participants=[],
                    opened_at=T0,
                    created_at=T0,
                    updated_at=T0,
                )
            )
        connection.execute(
            insert(project_constraints).values(
                constraint_id=constraint_id,
                principal_id=P,
                project_id=PROJECT,
                constraint_code="9.01",
                description=description,
                lifecycle_state=ConstraintLifecycleState.CLOSED.value,
                origin=ConstraintOrigin.LEGACY_WORKBOOK_IMPORT.value,
                record_quality=ConstraintRecordQuality.LEGACY_INCOMPLETE.value,
                version=1,
                created_at=T0,
                updated_at=T0,
            )
        )
    return constraint_id


def _party(engine: Engine, constraint_id: str, role: str, ordinal: int, label: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(project_constraint_parties).values(
                party_assignment_id=issue_identifier(IdKind.CONSTRAINT_PARTY_ASSIGNMENT),
                principal_id=P,
                constraint_id=constraint_id,
                role=role,
                ordinal=ordinal,
                party_kind="unresolved",
                entity_id=None,
                display_label=label,
                original_label=label,
                resolved_at=None,
                created_at=T0,
                updated_at=T0,
            )
        )


def _task(engine: Engine, title: str, description: str) -> str:
    task_id = issue_identifier(IdKind.TASK)
    with engine.begin() as connection:
        connection.execute(
            insert(tasks).values(
                task_id=task_id,
                principal_id=P,
                title=title,
                description=description,
                origin_kind="direct_principal",
                opened_at=T0,
                created_at=T0,
                updated_at=T0,
            )
        )
    return task_id


def _links(engine: Engine) -> set[tuple[str, str, str, str, str]]:
    t = source_entity_links
    with engine.begin() as connection:
        rows = connection.execute(
            select(t.c.source_kind, t.c.source_id, t.c.entity_id, t.c.role, t.c.method).where(
                t.c.principal_id == P
            )
        )
        return {tuple(row) for row in rows}


def _parties_snapshot(engine: Engine) -> list[tuple[object, ...]]:
    q = project_constraint_parties
    with engine.begin() as connection:
        return [
            tuple(row) for row in connection.execute(select(q).order_by(q.c.party_assignment_id))
        ]


def _kinds_seen(engine: Engine) -> list[str]:
    with engine.begin() as connection:
        store = SqlEntityLinkStore(connection)
        directory = EntityDirectory.build(store.directory(P), NOW)
        digests = {kind: directory.digest_for(kind) for kind in LINKED_KINDS}
        return sorted(s.kind.value for s in store.stale_sources(P, digests, 100))


@pytest.fixture
def world(migrated_engine: Engine) -> dict[str, str]:
    """Jo and Sam (persons), Example Glazing Co. and Northwind (organizations), a
    constraint with two party labels, a task and a mail, all indexed."""
    engine = migrated_engine
    jo = _entity(engine, "Jo Sample")
    sam = _entity(engine, "Sam Example")
    glazing = _entity(engine, "Example Glazing Co.", kind="organization")
    northwind = _entity(engine, "Northwind", kind="organization")
    constraint = _constraint(engine, "Waiting on Northwind for the frame drawings")
    _party(engine, constraint, "bic", 0, "Example Glazing Co")
    _party(engine, constraint, "responsible", 0, "Jo Sample")
    _party(engine, constraint, "responsible", 1, "Somebody Unknown")
    task = _task(engine, "Call Sam Example", "About the northwind shipment and Jo Sample.")
    mails = World(engine, principal_id=P, tag="elrb")
    # A second message, not indexed until a test indexes it.
    copy = mails.message(
        2,
        subject="Copy",
        text="Looping in Jo Sample.",
        when=at(21),
        participants=(("from", "nobody@example.test"),),
    )
    mail = mails.message(
        1,
        subject="Frames",
        text="Hi Jo Sample, Example Glazing Co. confirmed. Write to sam@example.test.",
        when=at(20),
        participants=(("from", "nobody@example.test"),),
    )
    _chunk(engine, Kind.CONSTRAINT, constraint, "1")
    _chunk(engine, Kind.TASK, task, "1")
    _chunk(engine, Kind.COMMUNICATION_MESSAGE, mail, "m1")
    return {
        "jo": jo,
        "sam": sam,
        "glazing": glazing,
        "northwind": northwind,
        "constraint": constraint,
        "task": task,
        "mail": mail,
        "copy": copy,
    }


def test_parties_and_mentions_link_by_the_exact_rules_and_a_second_pass_writes_nothing(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    parties_before = _parties_snapshot(migrated_engine)
    first = _pass(migrated_engine).run(P)
    assert _links(migrated_engine) == {
        ("constraint", w["constraint"], w["glazing"], "bic", "name_exact"),
        ("constraint", w["constraint"], w["jo"], "responsible", "name_exact"),
        ("constraint", w["constraint"], w["northwind"], "mention", "name_exact"),
        # The lower-case one-token organization is not a mention.
        ("task", w["task"], w["sam"], "mention", "name_exact"),
        ("task", w["task"], w["jo"], "mention", "name_exact"),
        # The address in the body is never a mention; the sender matches nothing.
        ("communication_message", w["mail"], w["jo"], "mention", "name_exact"),
        ("communication_message", w["mail"], w["glazing"], "mention", "name_exact"),
    }
    assert first.counts["sources_seen"] == 3
    assert first.counts["unresolved_party"] == 1
    assert first.counts["no_match"] == 1
    assert _parties_snapshot(migrated_engine) == parties_before

    second = _pass(migrated_engine).run(P)
    assert second.counts["sources_seen"] == 0
    assert second.counts["links_written"] == second.counts["links_removed"] == 0


def test_mail_participants_and_mentions_are_one_replace(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """The union: a participant link and a mention of the same entity collapse to the
    participant (ELR-1c); the source's indexed text still carries the mention."""
    w = world
    mail = w["copy"]
    _chunk(migrated_engine, Kind.COMMUNICATION_MESSAGE, mail, "m1")
    with migrated_engine.begin() as connection:
        connection.execute(
            insert(entity_communication_methods).values(
                communication_method_id=issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD),
                entity_id=w["jo"],
                principal_id=P,
                method_type_code="email",
                usage_context_code="corporate",
                normalized_value="nobody@example.test",
                display_value="nobody@example.test",
            )
        )
    _pass(migrated_engine).run(P)
    mine = {(e, r, m) for k, s, e, r, m in _links(migrated_engine) if s == mail}
    assert mine == {(w["jo"], "sender", "email_exact")}
    source = StaleSource(Kind.COMMUNICATION_MESSAGE, mail, "m1:p1")
    with migrated_engine.begin() as connection:
        loaded = SqlEntityLinkStore(connection).load(P, source)
    assert loaded.records and loaded.chunks
    assert all("Jo Sample" in chunk for chunk in loaded.chunks)


def test_a_party_edit_relinks_only_its_constraint(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    with migrated_engine.begin() as connection:
        connection.execute(
            update(project_constraint_parties)
            .where(project_constraint_parties.c.display_label == "Somebody Unknown")
            .values(display_label="Sam Example")
        )
    assert _kinds_seen(migrated_engine) == ["constraint"]
    report = _pass(migrated_engine).run(P)
    assert report.counts["sources_seen"] == 1
    assert (
        "constraint",
        world["constraint"],
        world["sam"],
        "responsible",
        "name_exact",
    ) in _links(migrated_engine)


def test_an_org_name_relinks_only_the_kinds_with_a_name_rule(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    _typed_name(migrated_engine, world["northwind"], "Northwind Frames")
    assert _kinds_seen(migrated_engine) == ["communication_message", "constraint", "task"]


def test_load_many_reads_the_indexed_text_of_several_kinds_in_order(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    w = world
    sources = [
        StaleSource(Kind.TASK, w["task"], "1"),
        StaleSource(Kind.CONSTRAINT, w["constraint"], "1"),
        StaleSource(Kind.TASK, "tsk_doesnotexist000001", "1"),
    ]
    with migrated_engine.begin() as connection:
        loaded = SqlEntityLinkStore(connection).load_many(P, sources)
    assert [s.source_id for s in loaded] == [s.source_id for s in sources]
    assert loaded[0].chunks and loaded[0].chunks[0].startswith("Call Sam Example")
    assert loaded[1].chunks and "Northwind" in loaded[1].chunks[0]
    assert {r["label"] for r in loaded[1].records} == {
        "Example Glazing Co",
        "Jo Sample",
        "Somebody Unknown",
    }
    assert loaded[2].chunks == () and loaded[2].records == ()


def test_coverage_dry_run_and_mention_sample_are_counts_and_pseudonyms_only(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    with _read_only(migrated_engine) as reader:
        rows = {row.kind: row for row in reader.coverage(P)}
        dry = {payload["source_kind"]: payload for payload in _dry_run(reader, P, 50)}
        sample = _mention_sample(reader, P, Kind.TASK, 10)
    assert rows["constraint"].roles == (
        ("bic", 1, 1),
        ("mention", 1, 1),
        ("responsible", 1, 1),
    )
    assert dry["constraint"]["sampled"] == 1
    assert dry["constraint"]["outcomes"] == {"unresolved_party": 1}
    top = dry["constraint"]["top_unlinked"]
    assert isinstance(top, list) and top[0]["outcome"] == "unresolved_party"
    assert sample[0]["source"] == pseudonym(world["task"])
    assert sample[0]["mentions"] == 2
    assert sample[-1] == {"source_kind": "task", "totals": {"sources": 1, "mentions": 2}}
    rendered = repr((dry, sample))
    for secret in ("Somebody", "Jo Sample", world["task"], world["jo"]):
        assert secret not in rendered


def test_a_normalized_canonical_name_never_makes_a_lowercase_mention(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """Production shape: the canonical name is stored case-folded, unlike the
    display name; the loader keeps it out of the mention dictionary."""
    wombat = _entity(migrated_engine, "Wombatco", kind="organization", canonical="wombatco")
    verb = _task(migrated_engine, "Files", "we will wombatco the files")
    name = _task(migrated_engine, "Hiring", "we hired Wombatco today")
    _chunk(migrated_engine, Kind.TASK, verb, "1")
    _chunk(migrated_engine, Kind.TASK, name, "1")
    with migrated_engine.begin() as connection:
        entries = SqlEntityLinkStore(connection).directory(P)
    held = {(e.value, e.as_written) for e in entries if e.entity_id == wombat}
    assert held == {("Wombatco", True), ("wombatco", False)}
    _pass(migrated_engine).run(P)
    linked = {(s, e) for k, s, e, r, _ in _links(migrated_engine) if r == "mention"}
    assert (name, wombat) in linked
    assert (verb, wombat) not in linked


def test_crowded_organizations_are_the_ones_with_enough_affiliated_persons(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """ELR-1c: an organization with two affiliated persons is crowded at 2, not at 3;
    one with a single person never is, and a retired affiliation does not count."""
    w = world
    pat = _entity(migrated_engine, "Pat Example")
    lee = _entity(migrated_engine, "Lee Example")
    rows = (
        ("poaf_elrc00000000001", w["jo"], w["glazing"], "active"),
        ("poaf_elrc00000000002", w["sam"], w["glazing"], "active"),
        ("poaf_elrc00000000003", pat, w["northwind"], "active"),
        ("poaf_elrc00000000004", lee, w["northwind"], "retired"),
    )
    with migrated_engine.begin() as connection:
        for affiliation, person, organization, state in rows:
            gone = {"retired_at": NOW, "effective_to": NOW} if state == "retired" else {}
            connection.execute(
                insert(entity_person_organization_affiliations).values(
                    affiliation_id=affiliation,
                    principal_id=P,
                    person_entity_id=person,
                    organization_entity_id=organization,
                    affiliation_type_code="employment",
                    state=state,
                    version=1,
                    **gone,
                )
            )
    with migrated_engine.connect() as connection:
        store = SqlEntityLinkStore(connection)
        assert store.crowded_organizations(P, 2) == {w["glazing"]}
        assert store.crowded_organizations(P, 3) == frozenset()
    # The pass: the crowded organization is no longer mentioned, the other still is.
    _pass(migrated_engine).run(P)
    mentioned = {e for k, s, e, r, m in _links(migrated_engine) if r == "mention"}
    assert w["glazing"] not in mentioned
    assert w["northwind"] in mentioned
