"""WP-ELR-1: source entity links against a live server.

The `database` tier, on a disposable head-migrated clone. What only a database can
show: that a pass links the indexed mail, meeting, transcript and standup item of
one Principal by the exact rules and a second pass writes nothing; that a source's
links are replaced in one transaction (a failing write leaves the old links and
state); that an attendee change or a new directory key re-resolves exactly what it
should; that the sweep drops the links of vanished sources and inactive entities;
that another Principal's directory never makes a key ambiguous; and the coverage
counts. It never writes an entity, an attendee or an identity row.

Every name, address and text here is invented.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime
from typing import Final

import pytest
from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from my_pa.application.entity_links import EntityLinkPass, EntityLinkSettings, EntityLinkStore
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.search.entity_links import (
    LINKED_KINDS,
    EntityDirectory,
    Link,
    LinkMethod,
    LinkRole,
    StaleSource,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind as Kind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.entity_links import SqlEntityLinkStore
from my_pa.infrastructure.persistence.tables import (
    embedding_chunks,
    entities,
    entity_aliases,
    entity_communication_methods,
    entity_names,
    meeting_attendees,
    meeting_transcripts,
    meetings,
    source_entity_link_states,
    source_entity_links,
    standup_items,
    standup_list_snapshots,
)
from tests.database.communications_search_world import World, at

pytestmark = pytest.mark.database

P: Final = "prn_entitylinksdb001"
OTHER: Final = "prn_entitylinksdb002"
NOW: Final = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
TRANSCRIPT: Final = (
    "[00:00:01] Jo Sample: opening\n[00:00:05] Sam Example: reply\n[00:00:09] Speaker 3: aside\n"
)


def _sessions(engine: Engine) -> Callable[[], AbstractContextManager[EntityLinkStore]]:
    @contextmanager
    def session() -> Iterator[EntityLinkStore]:
        with engine.begin() as connection:
            yield SqlEntityLinkStore(connection)

    return session


def _pass(engine: Engine, *, max_sources: int = 2000) -> EntityLinkPass:
    return EntityLinkPass(
        sessions=_sessions(engine),
        settings=EntityLinkSettings(max_sources=max_sources, max_seconds=60.0),
        clock=lambda: NOW,
    )


def _entity(engine: Engine, principal: str, name: str, *, kind: str = "person") -> str:
    entity_id = issue_identifier(IdKind.ENTITY)
    with engine.begin() as connection:
        connection.execute(
            insert(entities).values(
                entity_id=entity_id,
                principal_id=principal,
                entity_type=kind,
                canonical_name=name,
                display_name=name,
            )
        )
    return entity_id


def _email(engine: Engine, principal: str, entity_id: str, address: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(entity_communication_methods).values(
                communication_method_id=issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD),
                entity_id=entity_id,
                principal_id=principal,
                method_type_code="email",
                usage_context_code="corporate",
                normalized_value=address,
                display_value=address,
            )
        )


def _alias(engine: Engine, principal: str, entity_id: str, value: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(entity_aliases).values(
                alias_id=issue_identifier(IdKind.ENTITY_ALIAS),
                entity_id=entity_id,
                principal_id=principal,
                alias_type="preferred_name",
                normalized_value=value.lower(),
                display_value=value,
            )
        )


def _typed_name(engine: Engine, principal: str, entity_id: str, value: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            insert(entity_names).values(
                entity_name_id=issue_identifier(IdKind.ENTITY_NAME),
                entity_id=entity_id,
                principal_id=principal,
                name_type_code="legal",
                normalized_value=value.lower(),
                display_value=value,
            )
        )


def _chunk(engine: Engine, kind: Kind, source_id: str, version: str, when: datetime) -> None:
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
                item_time=when,
                chunking_version="chunks_v1",
                created_at=NOW,
            )
        )


def _meeting(engine: Engine, attendees: list[tuple[str | None, bool]]) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=P,
                title="Synthetic sync",
                start_at=datetime(2026, 12, 4, 13, tzinfo=UTC),
                timezone_name="UTC",
                status="scheduled",
                version=1,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        for email, organizer in attendees:
            connection.execute(
                insert(meeting_attendees).values(
                    attendee_id=issue_identifier(IdKind.MEETING_ATTENDEE),
                    principal_id=P,
                    meeting_id=meeting_id,
                    display_name="Someone",
                    email_normalized=email,
                    is_organizer=organizer,
                    added_at=NOW,
                )
            )
    return meeting_id


def _transcript(engine: Engine, meeting_id: str) -> str:
    transcript_id = issue_identifier(IdKind.MEETING_TRANSCRIPT)
    with engine.begin() as connection:
        connection.execute(
            insert(meeting_transcripts).values(
                transcript_id=transcript_id,
                principal_id=P,
                meeting_id=meeting_id,
                version_number=1,
                is_current=True,
                workspace_id="mcp",
                path="My PA/Meetings/synthetic/transcript.md",
                sha256=hashlib.sha256(TRANSCRIPT.encode()).hexdigest(),
                size_bytes=len(TRANSCRIPT),
                format="legacy_bare",
                utterance_count=3,
                last_offset_seconds=9,
                character_count=len(TRANSCRIPT),
                content_text=TRANSCRIPT,
                attached_by=P,
                attached_at=NOW,
            )
        )
    return transcript_id


def _standup(engine: Engine, member: str) -> str:
    snapshot_id = issue_identifier(IdKind.STANDUP_LIST_SNAPSHOT)
    with engine.begin() as connection:
        connection.execute(
            insert(standup_list_snapshots).values(
                snapshot_id=snapshot_id,
                principal_id=P,
                list_name="synthetic-standup",
                sha256=hashlib.sha256(snapshot_id.encode()).hexdigest(),
                size_bytes=10,
                workspace_id="mcp",
                path="My PA/Meetings/synthetic/standup-tracking.csv",
                as_of_date=date(2026, 12, 4),
                exported_at=NOW,
                ingested_at=NOW,
                parser_version="standup_csv_v1",
                row_count=1,
                rows_rejected=0,
                parse_warnings=0,
                warning_codes=[],
            )
        )
        connection.execute(
            insert(standup_items).values(
                principal_id=P,
                snapshot_id=snapshot_id,
                item_key="K-1",
                row_no=1,
                status="open",
                title="Order the trailer",
                team_member=member,
            )
        )
    return "synthetic-standup:K-1"


def _links(engine: Engine, principal: str = P) -> set[tuple[str, str, str, str, str]]:
    t = source_entity_links
    with engine.begin() as connection:
        rows = connection.execute(
            select(t.c.source_kind, t.c.source_id, t.c.entity_id, t.c.role, t.c.method).where(
                t.c.principal_id == principal
            )
        )
        return {tuple(row) for row in rows}


def _count(engine: Engine, table: object) -> int:
    with engine.begin() as connection:
        return int(connection.execute(select(func.count()).select_from(table)).scalar_one())  # type: ignore[arg-type]


def _digests(store: SqlEntityLinkStore) -> dict[Kind, str]:
    directory = EntityDirectory.build(store.directory(P), NOW)
    return {kind: directory.digest_for(kind) for kind in LINKED_KINDS}


def _kinds_seen(engine: Engine) -> list[str]:
    """The kinds a pass would resolve now, in its order."""
    with engine.begin() as connection:
        store = SqlEntityLinkStore(connection)
        return [s.kind.value for s in store.stale_sources(P, _digests(store), 100)]


@pytest.fixture
def world(migrated_engine: Engine) -> dict[str, str]:
    """Jo (email + name), Sam (email + alias), Acme (organization email), mail, a
    meeting, its transcript and a standup item, all indexed."""
    engine = migrated_engine
    jo = _entity(engine, P, "Jo Sample")
    _email(engine, P, jo, "jo.sample@example.test")
    sam = _entity(engine, P, "Samuel Example")
    _email(engine, P, sam, "sam@example.test")
    _alias(engine, P, sam, "Sam Example")
    acme = _entity(engine, P, "Acme Builders", kind="organization")
    _email(engine, P, acme, "office@acme.example.test")
    mail = World(engine, principal_id=P, tag="elr").message(
        1,
        subject="Synthetic subject",
        text="Synthetic body.",
        when=at(20),
        participants=(
            ("from", "jo.sample@example.test"),
            ("to", "office@acme.example.test"),
            ("cc", "nobody@example.test"),
        ),
    )
    meeting = _meeting(engine, [("jo.sample@example.test", True), ("sam@example.test", False)])
    transcript = _transcript(engine, meeting)
    item = _standup(engine, "Sam Example")
    _chunk(engine, Kind.COMMUNICATION_MESSAGE, mail, "m1", at(20))
    _chunk(engine, Kind.MEETING, meeting, "1", datetime(2026, 12, 4, 13, tzinfo=UTC))
    _chunk(engine, Kind.MEETING_TRANSCRIPT, transcript, "1:m1", datetime(2026, 12, 4, tzinfo=UTC))
    _chunk(engine, Kind.STANDUP_ITEM, item, "digest", datetime(2026, 12, 5, tzinfo=UTC))
    return {
        "jo": jo,
        "sam": sam,
        "acme": acme,
        "mail": mail,
        "meeting": meeting,
        "transcript": transcript,
        "item": item,
    }


def test_a_pass_links_every_kind_by_the_exact_rules_and_a_second_writes_nothing(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    first = _pass(migrated_engine).run(P)
    w = world
    assert _links(migrated_engine) == {
        ("communication_message", w["mail"], w["jo"], "sender", "email_exact"),
        ("communication_message", w["mail"], w["acme"], "recipient", "email_exact"),
        ("meeting", w["meeting"], w["jo"], "organizer", "email_exact"),
        ("meeting", w["meeting"], w["sam"], "attendee", "email_exact"),
        ("meeting_transcript", w["transcript"], w["jo"], "speaker", "name_exact"),
        ("meeting_transcript", w["transcript"], w["sam"], "speaker", "alias_exact"),
        ("standup_item", w["item"], w["sam"], "member", "alias_exact"),
    }
    assert first.counts["sources_seen"] == 4
    assert first.counts["sources_linked"] == 4
    assert first.counts["links_written"] == 7
    assert first.counts["no_match"] == 1
    assert first.counts["unresolved_speaker"] == 1
    assert _count(migrated_engine, source_entity_link_states) == 4

    second = _pass(migrated_engine).run(P)
    assert second.counts["sources_seen"] == 0
    assert second.counts["links_written"] == 0
    assert second.counts["links_removed"] == 0
    assert len(_links(migrated_engine)) == 7


def test_the_listing_is_newest_first_and_bounded(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    with migrated_engine.begin() as connection:
        store = SqlEntityLinkStore(connection)
        top = store.stale_sources(P, _digests(store), 2)
        every = store.stale_sources(P, _digests(store), 10)
    assert [s.source_id for s in top] == [world["item"], world["meeting"]]
    assert [s.source_id for s in every][2:] == [world["transcript"], world["mail"]]
    versions = {s.source_id: s.link_version for s in every}
    assert versions[world["mail"]] == "m1:p3"
    assert versions[world["meeting"]].startswith("1:a")
    assert versions[world["item"]].startswith("digest:m")


def test_an_attendee_change_relinks_only_that_meeting(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    with migrated_engine.begin() as connection:
        connection.execute(
            update(meeting_attendees)
            .where(meeting_attendees.c.email_normalized == "sam@example.test")
            .values(removed_at=NOW)
        )
    report = _pass(migrated_engine).run(P)
    assert report.counts["sources_seen"] == 1
    assert report.counts["links_removed"] == 1
    assert ("meeting", world["meeting"], world["sam"], "attendee", "email_exact") not in _links(
        migrated_engine
    )
    with migrated_engine.begin() as connection:
        attendee_entities = connection.execute(
            select(func.count()).where(meeting_attendees.c.entity_id.is_not(None))
        ).scalar_one()
    assert attendee_entities == 0


def test_a_new_directory_key_relinks_and_a_shared_one_is_ambiguous(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    twin = _entity(migrated_engine, P, "Jo Sample Twin")
    _email(migrated_engine, P, twin, "jo.sample@example.test")
    report = _pass(migrated_engine).run(P)
    assert report.counts["sources_seen"] == 4
    assert report.counts["ambiguous"] == 2
    linked = {(kind, entity, role) for kind, _, entity, role, _ in _links(migrated_engine)}
    assert ("communication_message", world["jo"], "sender") not in linked
    assert ("meeting", world["jo"], "organizer") not in linked
    # The transcript still names Jo by exact name: the twin's name differs.
    assert ("meeting_transcript", world["jo"], "speaker") in linked


def test_another_principals_directory_never_makes_a_key_ambiguous(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    other = _entity(migrated_engine, OTHER, "Jo Sample")
    _email(migrated_engine, OTHER, other, "jo.sample@example.test")
    _typed_name(migrated_engine, OTHER, other, "Sam Example")
    report = _pass(migrated_engine).run(P)
    assert report.counts.get("ambiguous", 0) == 0
    assert len(_links(migrated_engine)) == 7
    assert _links(migrated_engine, OTHER) == set()


def test_a_failing_replace_leaves_the_old_links_and_state(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    before = _links(migrated_engine)
    source = StaleSource(Kind.MEETING, world["meeting"], "1:changed")
    wanted = [Link("ent_doesnotexist0001", LinkRole.ATTENDEE, LinkMethod.EMAIL_EXACT)]
    with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
        SqlEntityLinkStore(connection).replace(P, source, "a" * 64, wanted, NOW)
    assert _links(migrated_engine) == before
    with migrated_engine.begin() as connection:
        version = connection.execute(
            select(source_entity_link_states.c.link_version).where(
                source_entity_link_states.c.source_id == world["meeting"]
            )
        ).scalar_one()
    assert version != "1:changed"


def test_the_sweep_drops_vanished_sources_and_inactive_entities(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    with migrated_engine.begin() as connection:
        connection.execute(
            embedding_chunks.delete().where(embedding_chunks.c.source_id == world["mail"])
        )
        connection.execute(
            update(entities).where(entities.c.entity_id == world["sam"]).values(status="inactive")
        )
    with migrated_engine.begin() as connection:
        removed = SqlEntityLinkStore(connection).sweep(P)
    # Two mail links, and Sam's attendee, speaker and member links.
    assert removed == 5
    remaining = _links(migrated_engine)
    assert all(row[1] != world["mail"] for row in remaining)
    assert all(row[2] != world["sam"] for row in remaining)
    assert _count(migrated_engine, source_entity_link_states) == 3


def test_coverage_counts_per_kind(migrated_engine: Engine, world: dict[str, str]) -> None:
    _pass(migrated_engine).run(P)
    with migrated_engine.begin() as connection:
        rows = {row.kind: row for row in SqlEntityLinkStore(connection).coverage(P)}
    assert set(rows) == {kind.value for kind in LINKED_KINDS}
    assert (rows["meeting"].sources, rows["meeting"].linked_sources, rows["meeting"].entities) == (
        1,
        1,
        2,
    )
    assert rows["communication_message"].entities == 2
    assert rows["meeting"].roles == (("attendee", 1, 1), ("organizer", 1, 1))
    assert rows["meeting_transcript"].roles == (("speaker", 2, 2),)
    assert (rows["meeting_note"].sources, rows["meeting_note"].linked_sources) == (0, 0)
    assert rows["meeting_note"].roles == ()


def test_an_email_key_relinks_only_the_kinds_that_resolve_by_email(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    _email(migrated_engine, P, world["sam"], "sam.second@example.test")
    assert sorted(_kinds_seen(migrated_engine)) == ["communication_message", "meeting"]
    report = _pass(migrated_engine).run(P)
    assert report.counts["sources_seen"] == 2
    assert report.counts["links_written"] == 0
    assert _pass(migrated_engine).run(P).counts["sources_seen"] == 0


def test_a_person_name_relinks_only_the_kinds_that_resolve_by_name(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    _alias(migrated_engine, P, world["jo"], "Joanna Sample")
    # A person name moves the person-name scope (speakers, members) and, since
    # ELR-1b, the all-names scope every mention kind reads (mail and meetings too).
    assert sorted(_kinds_seen(migrated_engine)) == [
        "communication_message",
        "meeting",
        "meeting_transcript",
        "standup_item",
    ]
    assert _pass(migrated_engine).run(P).counts["sources_seen"] == 4
    # An organization's name moves only the kinds with a name rule (mentions):
    # never the standup item, whose member rule reads person names only.
    _typed_name(migrated_engine, P, world["acme"], "Acme Builders Group")
    assert sorted(_kinds_seen(migrated_engine)) == [
        "communication_message",
        "meeting",
        "meeting_transcript",
    ]
    _pass(migrated_engine).run(P)
    assert _kinds_seen(migrated_engine) == []
    second = _pass(migrated_engine).run(P)
    assert second.counts["sources_seen"] == 0
    assert second.counts["links_written"] == second.counts["links_removed"] == 0


def test_a_never_linked_source_is_not_delayed_behind_refreshes(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """More stale sources than the budget: first links, then moved inputs, then
    digest-only refreshes, newest first within each."""
    _pass(migrated_engine).run(P)
    # Every email-scope source now needs a digest-only refresh...
    _email(migrated_engine, P, world["sam"], "sam.second@example.test")
    # ...the (older) mail's input moved too...
    with migrated_engine.begin() as connection:
        connection.execute(
            update(embedding_chunks)
            .where(embedding_chunks.c.source_id == world["mail"])
            .values(source_version="m2")
        )
    # ...and the oldest source of all has never been linked.
    fresh = _meeting(migrated_engine, [("jo.sample@example.test", False)])
    _chunk(migrated_engine, Kind.MEETING, fresh, "1", datetime(2026, 1, 1, tzinfo=UTC))
    with migrated_engine.begin() as connection:
        store = SqlEntityLinkStore(connection)
        order = [s.source_id for s in store.stale_sources(P, _digests(store), 10)]
    assert order == [fresh, world["mail"], world["meeting"]]
    report = _pass(migrated_engine, max_sources=1).run(P)
    assert report.counts["sources_seen"] == 1
    assert ("meeting", fresh, world["jo"], "attendee", "email_exact") in _links(migrated_engine)


def test_a_member_reassignment_relinks_with_the_index_version_unchanged(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    with migrated_engine.begin() as connection:
        connection.execute(update(standup_items).values(team_member="Jo Sample"))
    report = _pass(migrated_engine).run(P)
    assert report.counts["sources_seen"] == 1
    members = {(e, r) for k, _, e, r, _ in _links(migrated_engine) if k == "standup_item"}
    assert members == {(world["jo"], "member")}


def _retire_email(engine: Engine, address: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            update(entity_communication_methods)
            .where(entity_communication_methods.c.normalized_value == address)
            .values(state="retired", retired_at=NOW)
        )


def test_binding_an_address_links_existing_mail_after_the_next_pass_and_retiring_unlinks(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    """WP-ELR-2b: a directory change re-resolves the already-linked sources of the
    kinds whose scope it touches; nothing else, and nothing before the pass.

    The new address is bound with the default `unresolved` verification state: the
    email key reads every active method, verified or not.
    """
    first = _pass(migrated_engine).run(P)
    assert first.counts["directory_changed"] == 0
    cc_link = ("communication_message", world["mail"], world["sam"], "cc", "email_exact")
    assert cc_link not in _links(migrated_engine)

    # Unchanged directory: nothing is re-resolved.
    idle = _pass(migrated_engine).run(P)
    assert idle.counts["sources_seen"] == idle.counts["directory_changed"] == 0

    _email(migrated_engine, P, world["sam"], "nobody@example.test")
    # Not before the pass: the link is derived, never written by the binding.
    assert cc_link not in _links(migrated_engine)
    bound = _pass(migrated_engine).run(P)
    assert cc_link in _links(migrated_engine)
    # Mail and the meeting read the email scope; the transcript and item do not.
    assert bound.counts["sources_seen"] == bound.counts["directory_changed"] == 2
    assert bound.counts["links_written"] == 1
    assert _pass(migrated_engine).run(P).counts["sources_seen"] == 0

    _retire_email(migrated_engine, "nobody@example.test")
    retired = _pass(migrated_engine).run(P)
    assert cc_link not in _links(migrated_engine)
    assert retired.counts["directory_changed"] == 2
    assert retired.counts["links_removed"] == 1
    # Sam's other links are unchanged.
    assert ("meeting", world["meeting"], world["sam"], "attendee", "email_exact") in _links(
        migrated_engine
    )


def test_a_moved_input_is_not_counted_as_a_directory_change(
    migrated_engine: Engine, world: dict[str, str]
) -> None:
    _pass(migrated_engine).run(P)
    with migrated_engine.begin() as connection:
        connection.execute(update(standup_items).values(team_member="Jo Sample"))
    report = _pass(migrated_engine).run(P)
    assert report.counts["sources_seen"] == 1
    assert report.counts["directory_changed"] == 0
