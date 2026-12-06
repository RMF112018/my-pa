"""WP-LMR-3: semantic constraint signals against a live server.

The `database` tier, on a disposable head-migrated clone, with a fake judge. What only
a database can show: that the candidate read finds linked, indexed mail and nothing
else; that a judged pair becomes a `semantic` signal listed with its judge; that a
pair the title rules hold, or one a person dismissed, is never duplicated or
resurrected; that the title rules' rescans leave semantic signals alone while their
own evidence takes over an undecided one; that a version change rescans; that an
unreachable model or an unreadable answer leaves the message to be judged again;
that a confirmation links the message as evidence; and that the participant link
reads mail its title rules never matched, never through the owner's own address,
and reads a skipped message again once a conversation link appears.

Every identifier, subject and body here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection

from my_pa.application import constraint_semantic_signals as semantic_module
from my_pa.application import constraint_signals as sweep_module
from my_pa.application.constraint_semantic_signals import SemanticSignalSweep
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
)
from my_pa.domain.project_controls.semantic_signals import PROMPT_VERSION
from my_pa.domain.project_controls.signals import ItemKind, SignalHit, SignalReason
from my_pa.domain.relationship.entity import Entity, EntityStatus, EntityType
from my_pa.domain.relationship.normalization import normalize_name
from my_pa.domain.search.semantic_sources import Chunk, SemanticSourceKind, SourceDocument
from my_pa.infrastructure.persistence.constraint_signals import (
    SqlSemanticSignalStore,
    retire_stale_signals,
    thread_scores,
    upsert_signal,
)
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.entity import SqlEntityRepository
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    constraint_semantic_scans,
    constraint_signals,
    entity_communication_methods,
    entity_project_participations,
    project_constraint_evidence_links,
    project_entity_links,
)
from tests.database.communications_search_world import World
from tests.database.test_constraint_persistence_adapter import (
    PRINCIPAL_A,
    PRINCIPAL_B,
    PROJECT_A,
    _category,
    _published,
    _repository,
    _seed_project,
)
from tests.database.test_constraint_signals import (
    FENCE,
    LATER,
    NOW,
    SWITCHGEAR,
    TRAILER,
    _decide,
    _list,
    _mail,
    _seed,
    _signals,
    _sweeper,
)

pytestmark = pytest.mark.database

MODEL: Final = "vec:test"
JUDGE: Final = "judge:test"
#: One axis per Constraint, so the nearest is chosen by construction.
AXES: Final = {TRAILER: (1.0, 0.0, 0.0), FENCE: (0.0, 1.0, 0.0), SWITCHGEAR: (0.0, 0.0, 1.0)}


@dataclass
class _Judge:
    """A fake local model: answers `relevant` with the codes it is given."""

    codes: tuple[str, ...] = ("PRMT.05",)
    up: bool = True
    bad: bool = False
    requests: list[JudgeRequest] = field(default_factory=list)

    def available(self, *, fresh: bool = False) -> bool:
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:  # pragma: no cover
        raise AssertionError("never called")

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.requests.append(request)
        if self.bad:
            raise LocalModelBadOutput("judge_output_not_a_json_object")
        output: Mapping[str, object] = {"relevant": list(self.codes)}
        return JudgeResult(
            output=output,
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="0",
            latency_ms=1,
            input_truncated=False,
        )


class _Session:
    def __init__(self, connection: Connection) -> None:
        self.signals = SqlSemanticSignalStore(connection)
        self.index = SqlChunkRepository(connection)


def _semantic(engine: Engine, judge: _Judge, *, clock: datetime = NOW) -> SemanticSignalSweep:
    @contextmanager
    def session() -> Iterator[_Session]:
        with engine.begin() as connection:
            yield _Session(connection)

    return SemanticSignalSweep(
        session=session,  # type: ignore[arg-type]
        model=judge,
        embed_model=MODEL,
        judge_model=JUDGE,
        clock=lambda: clock,
    )


def _digest(engine: Engine, message_id: str) -> str:
    m = communication_messages
    with engine.begin() as connection:
        return str(
            connection.execute(
                select(
                    func.coalesce(
                        m.c.search_text_sha256,
                        func.encode(
                            func.sha256(func.convert_to(func.coalesce(m.c.subject, ""), "UTF8")),
                            "hex",
                        ),
                    )
                ).where(m.c.message_id == message_id)
            ).scalar_one()
        )


def _index(
    engine: Engine,
    kind: SemanticSourceKind,
    source_id: str,
    version: str,
    vector: tuple[float, ...],
    *,
    project_id: str | None = None,
    derived: bool = False,
) -> None:
    with engine.begin() as connection:
        SqlChunkRepository(connection).replace_source(
            PRINCIPAL_A,
            SourceDocument(
                kind=kind,
                source_id=source_id,
                source_version=version,
                title="t",
                body="b",
                derived=derived,
                project_id=project_id,
            ),
            [Chunk(chunk_no=0, text="t")],
            [vector],
            model=MODEL,
            chunking_version="chunks_v1",
            at=NOW,
        )


def _index_message(engine: Engine, message_id: str, vector: tuple[float, ...]) -> None:
    _index(
        engine,
        SemanticSourceKind.COMMUNICATION_MESSAGE,
        message_id,
        _digest(engine, message_id),
        vector,
    )


def _scans(engine: Engine) -> dict[str, Any]:
    with engine.begin() as connection:
        rows = connection.execute(select(constraint_semantic_scans)).all()
    return {row.message_id: row for row in rows}


@pytest.fixture
def staged(migrated_engine: Engine) -> Engine:
    with migrated_engine.begin() as connection:
        _seed(connection)
    for constraint_id, axis in AXES.items():
        _index(
            migrated_engine,
            SemanticSourceKind.CONSTRAINT,
            constraint_id,
            "1",
            axis,
            project_id=PROJECT_A,
        )
    return migrated_engine


def _thread(engine: Engine, tag: str, world: World | None = None) -> tuple[str, str]:
    """A title-matched message and a silent reply in its conversation, both indexed."""
    world = world or _world(engine, tag)
    named = _mail(
        world, 1, "Temp Fence Permit", "The Temp Fence Permit was filed.", conversation="cf"
    )
    reply = _mail(
        world,
        2,
        "Re: gate posts",
        "Gate posts go in Monday; the inspector is booked.",
        day=21,
        conversation="cf",
    )
    _index_message(engine, named, (0.1, 1.0, 0.0))
    _index_message(engine, reply, (0.2, 1.0, 0.1))
    _sweeper(engine).sweep(PRINCIPAL_A)
    return named, reply


def test_a_silent_reply_in_a_linked_conversation_is_flagged_and_listed_as_semantic(
    staged: Engine,
) -> None:
    named, reply = _thread(staged, "ma")
    assert [s.item_ref for s in _signals(staged)] == [named]  # the title rule misses the reply

    judge = _Judge()
    report = _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert report.counts["messages_judged"] == 2
    # The named message's pair is the title rule's: left alone, never duplicated.
    assert report.counts["signals_created"] == 1
    assert report.counts["signals_unchanged"] == 1
    by_item = {s.item_ref: s for s in _signals(staged)}
    assert len(_signals(staged)) == 2
    assert by_item[named].signal_source == "rule" and by_item[named].judge_model is None
    semantic = by_item[reply]
    assert (semantic.constraint_id, semantic.signal_source, semantic.state) == (
        FENCE,
        "semantic",
        "new",
    )
    assert (semantic.judge_model, semantic.prompt_version, semantic.rule_version) == (
        JUDGE,
        PROMPT_VERSION,
        "semantic_v1",
    )
    assert list(semantic.reasons) == ["semantic_judge"]
    # The judge saw the Fence first: the reply's vector is nearest its axis.
    assert judge.requests[0].user.splitlines()[1].startswith("- PRMT.05 [Sample Project]:")

    page = _list(staged)
    listed = {entry["item"]["item_ref"]: entry for entry in page["signals"]}  # type: ignore[index,union-attr]
    assert listed[reply]["signal_source"] == "semantic"
    assert listed[reply]["judge"] == {"model": JUDGE, "prompt_version": PROMPT_VERSION}
    assert listed[named]["signal_source"] == "rule" and listed[named]["judge"] is None

    again = _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert "messages_judged" not in again.counts
    assert len(judge.requests) == 2
    assert {row.outcome for row in _scans(staged).values()} == {"judged"}


def test_unlinked_or_unindexed_mail_is_never_read_nor_marked(staged: Engine) -> None:
    world = _world(staged, "mb")
    lone = _mail(world, 5, "Lunch", "Pizza at noon.", conversation="other")
    _index_message(staged, lone, (0.0, 1.0, 0.0))
    named, reply = _thread(staged, "mb", world)
    with staged.begin() as connection:  # the reply's index rows vanish
        SqlChunkRepository(connection).delete_sources(
            PRINCIPAL_A, SemanticSourceKind.COMMUNICATION_MESSAGE, None, [reply]
        )
    with staged.begin() as connection:  # the candidate read itself is the project test
        found = SqlSemanticSignalStore(connection).candidates(
            PRINCIPAL_A,
            since=NOW - timedelta(days=45),
            model=MODEL,
            rule_version="semantic_v1",
            prompt_version=PROMPT_VERSION,
            judge_model=JUDGE,
            max_bad_outputs=3,
            limit=50,
            as_of=NOW,
        )
    assert [row.message_id for row in found] == [named]
    judge = _Judge()
    _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert set(_scans(staged)) == {named}
    assert len(judge.requests) == 1


def test_another_principal_judges_nothing_of_these(staged: Engine) -> None:
    _thread(staged, "md")
    judge = _Judge()
    report = _semantic(staged, judge).sweep(PRINCIPAL_B)
    assert judge.requests == [] and _scans(staged) == {}
    assert report.counts == {"projects_without_open_constraints": 1}


def test_a_dismissed_semantic_pair_is_never_resurrected_even_under_a_new_prompt(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "me")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    [signal] = _signals(staged, item_ref=reply)
    assert _decide(staged, signal.signal_id, "dismiss")[0]["outcome"] == "dismissed"

    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(), clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["messages_judged"] == 2  # the new prompt rescans both
    [after] = _signals(staged, item_ref=reply)
    assert (after.signal_id, after.state, after.prompt_version) == (
        signal.signal_id,
        "dismissed",
        PROMPT_VERSION,
    )
    assert report.counts.get("signals_created", 0) == 0


def test_a_new_prompt_version_refreshes_an_undecided_semantic_signal(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "mf")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(), clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_refreshed"] == 1
    [after] = _signals(staged, item_ref=reply)
    assert (after.prompt_version, after.version) == ("csig-judge-v3", 2)
    assert {row.prompt_version for row in _scans(staged).values()} == {"csig-judge-v3"}


def test_a_rejudgement_that_names_nothing_retires_the_undecided_semantic_signal(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    named, _ = _thread(staged, "mg")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(codes=()), clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_retired"] == 1
    assert [s.item_ref for s in _signals(staged)] == [named]  # the rule's pair is untouched


def test_the_title_rules_rescan_leaves_semantic_signals_alone_and_their_evidence_takes_over(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "mh")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(sweep_module, "RULE_VERSION", "constraint_signal_v4")
    _sweeper(staged, clock=LATER).sweep(PRINCIPAL_A)  # rescans the reply, finds nothing
    [kept] = _signals(staged, item_ref=reply)
    assert kept.signal_source == "semantic"

    with staged.begin() as connection:  # the reply now names the title
        connection.execute(
            update(communication_messages)
            .where(communication_messages.c.message_id == reply)
            .values(search_text="The Temp Fence Permit gate posts.", search_text_sha256="c" * 64)
        )
    _sweeper(staged, clock=LATER + timedelta(hours=1)).sweep(PRINCIPAL_A)
    [taken] = _signals(staged, item_ref=reply)
    assert (taken.signal_id, taken.signal_source, taken.judge_model, taken.prompt_version) == (
        kept.signal_id,
        "rule",
        None,
        None,
    )


def test_the_model_asleep_marks_nothing_and_the_next_pass_judges(staged: Engine) -> None:
    _thread(staged, "mi")
    report = _semantic(staged, _Judge(up=False)).sweep(PRINCIPAL_A)
    assert report.counts == {"skipped_unavailable": 1, "self_addresses_excluded": 1}
    assert _scans(staged) == {}
    assert _semantic(staged, _Judge()).sweep(PRINCIPAL_A).counts["messages_judged"] == 2


def test_an_unreadable_answer_is_retried_a_bounded_number_of_times(staged: Engine) -> None:
    _thread(staged, "mj")
    bad = _Judge(bad=True)
    for attempt in range(1, 4):
        report = _semantic(staged, bad).sweep(PRINCIPAL_A)
        assert report.counts["judge_bad_output"] == 2
        assert {row.bad_output_count for row in _scans(staged).values()} == {attempt}
    report = _semantic(staged, bad).sweep(PRINCIPAL_A)
    assert "judge_bad_output" not in report.counts
    assert len(bad.requests) == 6


def test_confirming_a_semantic_signal_links_the_message_as_evidence(staged: Engine) -> None:
    _, reply = _thread(staged, "mk")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    [signal] = _signals(staged, item_ref=reply)
    [answer] = _decide(staged, signal.signal_id, "confirm")
    assert answer["outcome"] == "confirmed"
    with staged.begin() as connection:
        link = connection.execute(
            select(project_constraint_evidence_links).where(
                project_constraint_evidence_links.c.evidence_ref == reply
            )
        ).one()
    assert (link.constraint_id, link.evidence_kind) == (FENCE, "communication_message")
    assert _signals(staged, item_ref=reply)[0].evidence_link_id == link.evidence_link_id


def test_an_undecided_semantic_signal_of_an_old_version_outside_the_window_is_removed(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "ml")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(), clock=NOW + timedelta(days=60)).sweep(PRINCIPAL_A)
    assert report.counts["signals_expired"] == 1
    assert _signals(staged, item_ref=reply) == []
    assert len(_signals(staged, signal_source="rule")) == 1


def test_the_semantic_scan_ledger_refuses_an_inconsistent_row(staged: Engine) -> None:
    from sqlalchemy.exc import IntegrityError

    _thread(staged, "mm")
    with pytest.raises(IntegrityError), staged.begin() as connection:
        connection.execute(
            constraint_semantic_scans.insert().values(
                principal_id=PRINCIPAL_A,
                message_id="cmsg_semanticaaaa0001",
                content_digest="a" * 64,
                rule_version="semantic_v1",
                prompt_version=PROMPT_VERSION,
                judge_model=JUDGE,
                outcome="judged",
                bad_output_count=2,
                scanned_at=NOW,
            )
        )
    with pytest.raises(IntegrityError), staged.begin() as connection:
        connection.execute(
            update(constraint_signals).values(signal_source="semantic")
        )  # a semantic row must name its judge


def test_the_title_rules_expiry_never_removes_a_current_semantic_signal(staged: Engine) -> None:
    _, reply = _thread(staged, "mn")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    _sweeper(staged, clock=NOW + timedelta(days=60)).sweep(PRINCIPAL_A)
    [kept] = _signals(staged, item_ref=reply)
    assert kept.signal_source == "semantic"


# --- the participant link (owner ruling 2026-12-06) --------------------------------------

PROJECT_C: Final = "prj_adaptercccc0003cccc"
CATEGORY_C: Final = "ccat_adaptercccc0003ccc"
SITE: Final = "cst_signalcccc0005cccc"
PARTNER: Final = "ent_semparty0001aaaa"
OWNER: Final = "ent_semowner0001aaaa"
PROJECT_ENTITIES: Final = {PROJECT_A: "ent_semproj0001aaaa", PROJECT_C: "ent_semproj0003cccc"}
PARTNER_MAIL: Final = "partner@example.invalid"
OWNER_MAIL: Final = "owner@example.invalid"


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
    connection: Connection, n: int, person: str, address: str, *, state: str = "active"
) -> None:
    connection.execute(
        insert(entity_communication_methods).values(
            communication_method_id=f"ecmm_semparty{n:04d}aaaa",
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
    for k, project_entity in enumerate(PROJECT_ENTITIES.values()):
        connection.execute(
            insert(entity_project_participations).values(
                participation_id=f"eppt_semparty{n:04d}{k:04d}",
                principal_id=PRINCIPAL_A,
                project_entity_id=project_entity,
                participant_entity_id=person,
                project_display_name="Synthetic Participant",
                role_basis_code="contractual",
                stakeholder_side_code="consultant",
                stakeholder_class_code="core",
                relationship_status_code="active",
                state=state,
                version=1,
            )
        )


@pytest.fixture
def parties(staged: Engine) -> Engine:
    """A second Project with one open Constraint; a partner and the owner on both."""
    with staged.begin() as connection:
        _seed_project(connection, PRINCIPAL_A, PROJECT_C)
        repository = _repository(connection)
        repository.insert_category(
            PRINCIPAL_A, _category(category_id=CATEGORY_C, project_id=PROJECT_C, prefix="SITE")
        )
        repository.insert_constraint(
            PRINCIPAL_A,
            _published(
                constraint_id=SITE,
                project_id=PROJECT_C,
                category_id=CATEGORY_C,
                constraint_code="SITE.01",
                description="Fitness Center slab pour",
                reference=None,
            ),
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
        _participates(connection, 1, PARTNER, PARTNER_MAIL)
        _participates(connection, 2, OWNER, OWNER_MAIL)
    _index(staged, SemanticSourceKind.CONSTRAINT, SITE, "1", (0.0, 0.6, 0.8), project_id=PROJECT_C)
    return staged


def _world(engine: Engine, tag: str) -> World:
    """One mail world per test, with the owner's sent copy that makes OWNER_MAIL theirs."""
    world = World(engine, principal_id=PRINCIPAL_A, tag=tag)
    _mail_from(world, 90, "Sent note", "Owner wrote this.", [("from", OWNER_MAIL)])
    return world


def _mail_from(
    world: World,
    n: int,
    subject: str,
    text: str,
    participants: list[tuple[str, str]],
    *,
    conversation: str | None = None,
) -> str:
    lanes = (
        (("sent", "verified"),) if participants[0][1] == OWNER_MAIL else (("inbox", "verified"),)
    )
    return world.message(
        n,
        subject=subject,
        text=text,
        when=datetime(2026, 11, 20, 9, n % 50, tzinfo=UTC),
        conversation=conversation,
        participants=participants,
        lanes=lanes,
    )


def _candidates(engine: Engine, exclude: tuple[str, ...]) -> list[str]:
    with engine.begin() as connection:
        found = SqlSemanticSignalStore(connection).candidates(
            PRINCIPAL_A,
            since=NOW - timedelta(days=45),
            model=MODEL,
            rule_version="semantic_v1",
            prompt_version=PROMPT_VERSION,
            judge_model=JUDGE,
            max_bad_outputs=3,
            limit=50,
            as_of=NOW,
            exclude_addresses=exclude,
        )
    return [row.message_id for row in found]


def test_a_participant_link_reads_mail_no_title_rule_matched_across_its_projects(
    parties: Engine,
) -> None:
    world = _world(parties, "pa")
    quiet = _mail_from(
        world,
        1,
        "Gate posts",
        "Gate posts go in Monday; the inspector is booked.",
        [("from", PARTNER_MAIL), ("to", OWNER_MAIL)],
    )
    _index_message(parties, quiet, (0.1, 1.0, 0.0))
    assert _signals(parties) == []  # no conversation link at all
    with parties.begin() as connection:
        store = SqlSemanticSignalStore(connection)
        assert store.self_addresses(PRINCIPAL_A) == (OWNER_MAIL,)
        assert store.linked_projects(PRINCIPAL_A, quiet) == []
        assert store.participant_projects(
            PRINCIPAL_A, quiet, as_of=NOW, exclude_addresses=(OWNER_MAIL,)
        ) == sorted([PROJECT_A, PROJECT_C])
    assert _candidates(parties, (OWNER_MAIL,)) == [quiet]

    judge = _Judge(codes=("PRMT.05",))
    report = _semantic(parties, judge).sweep(PRINCIPAL_A)
    assert report.counts["messages_judged"] == 1
    assert report.counts["participant_linked"] == 1 and report.counts["multi_project"] == 1
    [request] = judge.requests
    assert "mail about a different project than the constraint's is not relevant" in (
        request.system
    )
    lines = [line for line in request.user.splitlines() if line.startswith("- ")]
    # One ranking across both Projects: the Fence, then the other Project's slab.
    assert [line.split(" ")[1] for line in lines[:2]] == ["PRMT.05", "SITE.01"]
    [signal] = _signals(parties)
    assert (signal.item_ref, signal.constraint_id, signal.project_id) == (quiet, FENCE, PROJECT_A)
    assert signal.signal_source == "semantic"


def test_the_owner_own_address_never_links_a_message(parties: Engine) -> None:
    world = _world(parties, "pb")
    mine = _mail_from(world, 1, "Gate posts", "Note to self.", [("from", OWNER_MAIL)])
    _index_message(parties, mine, (0.1, 1.0, 0.0))
    assert _candidates(parties, ()) == [mine]  # the owner takes part in both Projects
    assert _candidates(parties, (OWNER_MAIL,)) == []
    judge = _Judge()
    _semantic(parties, judge).sweep(PRINCIPAL_A)
    assert judge.requests == [] and mine not in _scans(parties)


#: How the partner's link is ended, and whether the partner still links afterwards.
ENDINGS: Final = {
    "retired_participation": (entity_project_participations, {"state": "retired"}, False),
    "retired_method": (entity_communication_methods, {"state": "retired"}, False),
    "completed": (entity_project_participations, {"relationship_status_code": "completed"}, False),
    "terminated": (
        entity_project_participations,
        {"relationship_status_code": "terminated"},
        False,
    ),
    "ended": (entity_project_participations, {"effective_to": NOW - timedelta(days=1)}, False),
    "ends_later": (entity_project_participations, {"effective_to": NOW + timedelta(days=30)}, True),
}


@pytest.mark.parametrize("ending", sorted(ENDINGS))
def test_only_a_current_participation_and_email_method_link(parties: Engine, ending: str) -> None:
    table, values, links = ENDINGS[ending]
    column = (
        table.c.entity_id
        if table is entity_communication_methods
        else table.c.participant_entity_id
    )
    with parties.begin() as connection:
        connection.execute(update(table).where(column == PARTNER).values(**values))
    world = _world(parties, "pc")
    quiet = _mail_from(world, 1, "Gate posts", "Gate posts Monday.", [("from", PARTNER_MAIL)])
    _index_message(parties, quiet, (0.1, 1.0, 0.0))
    assert _candidates(parties, (OWNER_MAIL,)) == ([quiet] if links else [])
    with parties.begin() as connection:
        found = SqlSemanticSignalStore(connection).participant_projects(
            PRINCIPAL_A, quiet, as_of=NOW, exclude_addresses=(OWNER_MAIL,)
        )
    assert bool(found) is links


def test_a_far_participant_only_message_is_skipped_until_a_conversation_link_appears(
    parties: Engine,
) -> None:
    world = _world(parties, "pd")
    far = _mail_from(
        world, 1, "Holiday party", "Bring a dish.", [("from", PARTNER_MAIL)], conversation="cq"
    )
    _index_message(parties, far, (-1.0, -1.0, -1.0))
    judge = _Judge()
    report = _semantic(parties, judge).sweep(PRINCIPAL_A)
    assert judge.requests == []
    assert report.counts["skipped_no_close_constraint"] == 1
    assert _scans(parties)[far].outcome == "skipped"
    assert _candidates(parties, (OWNER_MAIL,)) == []  # the skip holds

    # A title-matched message joins the conversation an hour later: read it again.
    named = _mail(
        world, 2, "Temp Fence Permit", "The Temp Fence Permit was filed.", conversation="cq"
    )
    _index_message(parties, named, (0.0, 1.0, 0.0))
    _sweeper(parties, clock=LATER).sweep(PRINCIPAL_A)
    assert far in _candidates(parties, (OWNER_MAIL,))
    again = _semantic(parties, judge, clock=LATER).sweep(PRINCIPAL_A)
    assert "skipped_no_close_constraint" not in again.counts
    assert {request.prompt_version for request in judge.requests} == {PROMPT_VERSION}
    assert _scans(parties)[far].outcome == "judged"


def test_a_skipped_message_in_a_linked_conversation_is_not_read_again(staged: Engine) -> None:
    world = _world(staged, "pe")
    _thread(staged, "pe", world)
    invite = _mail(world, 3, "Accepted: Fence walk", "Accepted.", day=21, conversation="cf")
    _index_message(staged, invite, (0.0, 1.0, 0.0))
    report = _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    assert report.counts["skipped_calendar"] == 1
    assert invite not in _candidates(staged, ())  # its link is older than its skip


# --- review fixes (2026-12-06) -------------------------------------------------------------


def _semantic_pair(engine: Engine, message_id: str, constraint_id: str) -> None:
    with engine.begin() as connection:
        SqlSemanticSignalStore(connection).upsert(
            PRINCIPAL_A,
            project_id=PROJECT_A,
            constraint_id=constraint_id,
            item_ref=message_id,
            item_time=NOW - timedelta(days=2),
            score=60,
            rule_version="semantic_v1",
            prompt_version=PROMPT_VERSION,
            judge_model=JUDGE,
            at=NOW,
        )


def test_a_semantic_signal_neither_links_a_conversation_nor_carries_along_it(
    staged: Engine,
) -> None:
    world = _world(staged, "ra")
    first = _mail(world, 1, "Gate posts", "Posts Monday.", conversation="cs")
    second = _mail(world, 2, "Re: gate posts", "And the gate.", day=21, conversation="cs")
    _index_message(staged, first, (0.1, 1.0, 0.0))
    _index_message(staged, second, (0.2, 1.0, 0.1))
    _semantic_pair(staged, first, FENCE)
    # The judge's own pointer on the first message links neither message.
    assert _candidates(staged, ()) == []
    with staged.begin() as connection:
        assert thread_scores(connection, PRINCIPAL_A, "cs", exclude_ref=second) == {}
        store = SqlSemanticSignalStore(connection)
        assert store.linked_projects(PRINCIPAL_A, second) == []


def test_the_rule_taking_over_a_semantic_pair_lets_the_judge_restore_it(staged: Engine) -> None:
    _, reply = _thread(staged, "rb")
    judge = _Judge()
    _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert {s.signal_source for s in _signals(staged, item_ref=reply)} == {"semantic"}
    assert reply in _scans(staged)
    hit = SignalHit(constraint_id=FENCE, score=70, reasons=(SignalReason.TITLE_PHRASE,))
    with staged.begin() as connection:  # the title rules take the pair over ...
        upsert_signal(
            connection,
            PRINCIPAL_A,
            project_id=PROJECT_A,
            item_kind=ItemKind.COMMUNICATION_MESSAGE,
            item_ref=reply,
            item_time=NOW - timedelta(days=1),
            hit=hit,
            candidate_score=None,
            rule_version="constraint_signal_v3",
            at=LATER,
        )
    assert {s.signal_source for s in _signals(staged, item_ref=reply)} == {"rule"}
    assert reply not in _scans(staged)  # ... and the judge's scan is forgotten
    with staged.begin() as connection:  # ... then let it go on a later rescan
        retire_stale_signals(
            connection,
            PRINCIPAL_A,
            item_kind=ItemKind.COMMUNICATION_MESSAGE,
            item_ref=reply,
            keep_constraint_ids=(),
            keep_candidate_projects=(),
        )
    assert _signals(staged, item_ref=reply) == []
    report = _semantic(staged, judge, clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_created"] == 1
    [restored] = _signals(staged, item_ref=reply)
    assert (restored.constraint_id, restored.signal_source) == (FENCE, "semantic")


DERIVED_SOURCE: Final = "cst_signalderived0001"


def test_the_one_read_scores_exactly_as_nearest_per_project_and_chunk(parties: Engine) -> None:
    vectors = [(0.1, 1.0, 0.0), (0.7, 0.2, 0.7), (-0.3, 0.4, 0.9)]
    queries = [tuple(v / sum(x * x for x in vec) ** 0.5 for v in vec) for vec in vectors]
    projects = [PROJECT_A, PROJECT_C]
    # Derived text is never scored, by either read, however close it is.
    _index(
        parties,
        SemanticSourceKind.CONSTRAINT,
        DERIVED_SOURCE,
        "1",
        queries[0],
        project_id=PROJECT_A,
        derived=True,
    )
    with parties.begin() as connection:
        index = SqlChunkRepository(connection)
        one_read = {
            hit.source_id: hit.score
            for hit in index.nearest_sources(
                PRINCIPAL_A,
                queries,
                model=MODEL,
                source_kinds=(SemanticSourceKind.CONSTRAINT,),
                project_ids=projects,
            )
        }
        expected: dict[str, float] = {}
        for project in projects:
            for query in queries:
                for hit in index.nearest(
                    PRINCIPAL_A,
                    query,
                    model=MODEL,
                    source_kinds=(SemanticSourceKind.CONSTRAINT,),
                    project_id=project,
                    limit=5000,
                    best_per_source=True,
                ):
                    expected[hit.source_id] = max(hit.score, expected.get(hit.source_id, -2.0))
        only_a = index.nearest_sources(
            PRINCIPAL_A,
            queries,
            model=MODEL,
            source_kinds=(SemanticSourceKind.CONSTRAINT,),
            project_ids=[PROJECT_A],
        )
    assert one_read == expected and set(one_read) == {TRAILER, FENCE, SWITCHGEAR, SITE}
    assert SITE not in {hit.source_id for hit in only_a}
