"""WP-LMR-1: the shared vector index against a live server.

The `database` tier, on a disposable head-migrated clone, with a deterministic fake
model (no runtime needed). What only a database can show: that the sweep reads
each source kind's current rows through the registry and indexes them once, that a
new version replaces the old rows and a vanished source's rows go, that one
Principal's sweep and search never see another's rows, that `nearest` orders by
cosine and honours every filter (kinds, Project, time window, derived), and that
the table's CHECKs hold. Every identifier and text here is synthetic.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from sqlalchemy import Engine, delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from my_pa.application.embedding_sweep import IndexSweep
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.search.semantic_sources import (
    CHUNKING_VERSION,
    Chunk,
    SemanticSourceKind,
    SourceDocument,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.embedding_chunks import (
    SqlChunkRepository,
    pack_vector,
    unpack_vector,
)
from my_pa.infrastructure.persistence.tables import embedding_chunks, tasks
from tests.database.communications_search_world import World as MailWorld
from tests.database.test_meeting_record import V1_ONE, V1_TWO
from tests.database.test_meeting_record import World as MeetingWorld
from tests.database.test_meeting_record import world as world  # the fixture, re-exported

pytestmark = pytest.mark.database

PRINCIPAL_A: Final = "prn_lmrindexaaaa0001"
PRINCIPAL_B: Final = "prn_lmrindexbbbb0001"
MODEL: Final = "embedder:test"
DIMS: Final = 8
WHEN: Final = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
NOW: Final = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def fake_vector(text: str) -> tuple[float, ...]:
    """A deterministic unit vector for a text (its digest's first `DIMS` bytes)."""
    raw = [byte - 127.5 for byte in hashlib.sha256(text.encode()).digest()[:DIMS]]
    norm = math.sqrt(sum(value * value for value in raw))
    return tuple(value / norm for value in raw)


class FakeModel:
    """A `LocalModelPort` that answers from `fake_vector` and counts its calls."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.up = True

    def available(self) -> bool:
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:
        self.texts.extend(request.texts)
        return EmbedResult(
            vectors=tuple(fake_vector(text) for text in request.texts),
            model=MODEL,
            dims=DIMS,
            truncated=tuple(False for _ in request.texts),
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise AssertionError


def sweeper(engine: Engine, model: FakeModel, *, index_captures: bool = False) -> IndexSweep:
    @contextmanager
    def session() -> Iterator[SqlChunkRepository]:
        with engine.begin() as connection:
            yield SqlChunkRepository(connection)

    return IndexSweep(
        session=session,
        model=model,
        model_name=MODEL,
        clock=lambda: NOW,
        index_captures=index_captures,
    )


def seed_task(engine: Engine, principal_id: str, title: str, description: str = "") -> str:
    task_id = issue_identifier(IdKind.TASK)
    with engine.begin() as connection:
        connection.execute(
            insert(tasks).values(
                task_id=task_id,
                principal_id=principal_id,
                title=title,
                description=description or None,
                origin_kind="direct_principal",
                opened_at=WHEN,
                created_at=WHEN,
                updated_at=WHEN,
            )
        )
    return task_id


def rows(engine: Engine, principal_id: str) -> list[tuple[str, str, str, int]]:
    with engine.begin() as connection:
        return [
            (row.source_kind, row.source_id, row.source_version, row.chunk_no)
            for row in connection.execute(
                select(embedding_chunks)
                .where(embedding_chunks.c.principal_id == principal_id)
                .order_by(
                    embedding_chunks.c.source_kind,
                    embedding_chunks.c.source_id,
                    embedding_chunks.c.chunk_no,
                )
            )
        ]


def test_the_sweep_indexes_current_sources_once(migrated_engine: Engine) -> None:
    task = seed_task(migrated_engine, PRINCIPAL_A, "Order the tower crane", "Lead time 6 weeks")
    mail = MailWorld(migrated_engine, principal_id=PRINCIPAL_A, tag="lmr")
    message = mail.message(1, subject="Crane delivery", text="Arrives Monday.", when=WHEN)
    model = FakeModel()
    sweep = sweeper(migrated_engine, model)

    first = sweep.sweep(PRINCIPAL_A)
    assert first.counts["sources_indexed"] == 2
    assert first.counts["chunks_written"] == 2
    assert set(rows(migrated_engine, PRINCIPAL_A)) == {
        ("task", task, "1", 0),
        ("communication_message", message, _version(migrated_engine, message), 0),
    }
    assert "Order the tower crane\n\nLead time 6 weeks" in model.texts
    assert "Crane delivery\n\nArrives Monday." in model.texts
    with migrated_engine.begin() as connection:
        stored = connection.execute(
            select(embedding_chunks).where(embedding_chunks.c.source_id == task)
        ).one()
    assert stored.dims == DIMS and len(stored.vector) == 4 * DIMS
    decoded = unpack_vector(stored.vector, DIMS)
    expected = fake_vector("Order the tower crane\n\nLead time 6 weeks")
    assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(decoded, expected, strict=True))
    assert (
        stored.text_digest
        == hashlib.sha256(b"Order the tower crane\n\nLead time 6 weeks").hexdigest()
    )
    assert stored.chunking_version == CHUNKING_VERSION
    assert stored.model == MODEL and stored.derived is False

    model.texts.clear()
    assert sweep.sweep(PRINCIPAL_A).counts == {}
    assert model.texts == []


def _version(engine: Engine, message_id: str) -> str:
    from my_pa.infrastructure.persistence.tables import communication_messages as m

    with engine.begin() as connection:
        return str(
            connection.execute(
                select(m.c.search_text_sha256).where(m.c.message_id == message_id)
            ).scalar_one()
        )


def test_a_new_version_replaces_the_rows_and_a_vanished_source_is_removed(
    migrated_engine: Engine,
) -> None:
    kept = seed_task(migrated_engine, PRINCIPAL_A, "Pour the slab")
    gone = seed_task(migrated_engine, PRINCIPAL_A, "Temporary fence")
    sweep = sweeper(migrated_engine, FakeModel())
    sweep.sweep(PRINCIPAL_A)
    with migrated_engine.begin() as connection:
        connection.execute(
            update(tasks)
            .where(tasks.c.task_id == kept)
            .values(title="Pour the slab on Friday", version=2)
        )
        connection.execute(delete(tasks).where(tasks.c.task_id == gone))

    report = sweep.sweep(PRINCIPAL_A)
    assert report.counts["sources_removed"] == 1
    assert report.counts["sources_indexed"] == 1
    assert rows(migrated_engine, PRINCIPAL_A) == [("task", kept, "2", 0)]


def test_derived_mail_is_marked_and_excluded_unless_asked_for(migrated_engine: Engine) -> None:
    mail = MailWorld(migrated_engine, principal_id=PRINCIPAL_A, tag="lmd")
    digest = mail.message(1, subject="Daily Brief", text="Crane summary.", when=WHEN)
    real = mail.message(2, subject="Crane", text="Crane summary.", when=WHEN)
    sweeper(migrated_engine, FakeModel()).sweep(PRINCIPAL_A)
    query = fake_vector("Crane\n\nCrane summary.")
    with migrated_engine.begin() as connection:
        repository = SqlChunkRepository(connection)
        kinds = [SemanticSourceKind.COMMUNICATION_MESSAGE]
        default = repository.nearest(PRINCIPAL_A, query, model=MODEL, source_kinds=kinds)
        widened = repository.nearest(
            PRINCIPAL_A, query, model=MODEL, source_kinds=kinds, include_derived=True
        )
    assert [hit.source_id for hit in default] == [real]
    assert {hit.source_id for hit in widened} == {real, digest}


def test_one_principal_never_sees_anothers_rows(migrated_engine: Engine) -> None:
    seed_task(migrated_engine, PRINCIPAL_A, "Shared words")
    model = FakeModel()
    report = sweeper(migrated_engine, model).sweep(PRINCIPAL_B)
    assert report.counts == {}
    assert rows(migrated_engine, PRINCIPAL_B) == []
    sweeper(migrated_engine, model).sweep(PRINCIPAL_A)
    with migrated_engine.begin() as connection:
        hits = SqlChunkRepository(connection).nearest(
            PRINCIPAL_B,
            fake_vector("Shared words"),
            model=MODEL,
            source_kinds=list(SemanticSourceKind),
        )
        assert hits == []
        # And B's removal of "vanished" sources cannot reach A's rows.
        removed = SqlChunkRepository(connection).delete_sources(
            PRINCIPAL_B,
            SemanticSourceKind.TASK,
            MODEL,
            [source_id for _, source_id, _, _ in rows(migrated_engine, PRINCIPAL_A)],
        )
    assert removed == 0
    assert len(rows(migrated_engine, PRINCIPAL_A)) == 1


def _place(
    engine: Engine,
    source_id: str,
    vector: tuple[float, ...],
    *,
    kind: SemanticSourceKind = SemanticSourceKind.TASK,
    project_id: str | None = None,
    item_time: datetime | None = WHEN,
    derived: bool = False,
    model: str = MODEL,
) -> None:
    document = SourceDocument(
        kind=kind,
        source_id=source_id,
        source_version="1",
        title=None,
        body="x",
        derived=derived,
        project_id=project_id,
        item_time=item_time,
    )
    with engine.begin() as connection:
        SqlChunkRepository(connection).replace_source(
            PRINCIPAL_A,
            document,
            [Chunk(chunk_no=0, text=source_id, locator={"start_char": 0})],
            [vector],
            model=model,
            chunking_version=CHUNKING_VERSION,
            at=NOW,
        )


def _unit(*values: float) -> tuple[float, ...]:
    norm = math.sqrt(sum(value * value for value in values))
    return tuple(value / norm for value in values)


def test_nearest_orders_by_cosine_and_honours_every_filter(migrated_engine: Engine) -> None:
    project = "prj_lmrproject0001"
    _place(migrated_engine, "exact", _unit(1, 0, 0), project_id=project)
    _place(migrated_engine, "close", _unit(1, 0.2, 0), item_time=WHEN - timedelta(days=30))
    _place(migrated_engine, "far", _unit(0, 0, 1), item_time=None)
    _place(migrated_engine, "meeting", _unit(1, 0.1, 0), kind=SemanticSourceKind.MEETING)
    _place(migrated_engine, "derived", _unit(1, 0, 0), derived=True)
    _place(migrated_engine, "other_model", _unit(1, 0, 0), model="other:model")
    _place(migrated_engine, "other_dims", _unit(1, 0, 0, 0))
    query = _unit(1, 0, 0)
    tasks_only = [SemanticSourceKind.TASK]
    with migrated_engine.begin() as connection:
        repository = SqlChunkRepository(connection)

        def ids(**filters: object) -> list[str]:
            hits = repository.nearest(PRINCIPAL_A, query, model=MODEL, **filters)  # type: ignore[arg-type]
            return [hit.source_id for hit in hits]

        assert ids(source_kinds=tasks_only) == ["exact", "close", "far"]
        assert ids(source_kinds=[*tasks_only, SemanticSourceKind.MEETING], limit=3) == [
            "exact",
            "meeting",
            "close",
        ]
        assert ids(source_kinds=tasks_only, project_id=project) == ["exact"]
        assert ids(source_kinds=tasks_only, from_utc=WHEN - timedelta(days=1)) == ["exact"]
        assert ids(source_kinds=tasks_only, to_utc=WHEN) == ["close"]
        assert ids(source_kinds=tasks_only, include_derived=True)[:2] == ["derived", "exact"]
        [top] = repository.nearest(
            PRINCIPAL_A, query, model=MODEL, source_kinds=tasks_only, limit=1
        )
    assert math.isclose(top.score, 1.0, rel_tol=1e-6)
    assert top.project_id == project and top.item_time == WHEN
    assert top.locator == {"start_char": 0}
    assert (top.source_kind, top.source_version, top.chunk_no) == ("task", "1", 0)


def test_the_table_refuses_what_its_checks_forbid(migrated_engine: Engine) -> None:
    good = {
        "principal_id": PRINCIPAL_A,
        "source_kind": "task",
        "source_id": "tsk_x",
        "source_version": "1",
        "chunk_no": 0,
        "model": MODEL,
        "dims": 2,
        "vector": pack_vector([0.6, 0.8]),
        "text_digest": "a" * 64,
        "derived": False,
        "chunking_version": CHUNKING_VERSION,
        "created_at": NOW,
    }
    with migrated_engine.begin() as connection:
        connection.execute(insert(embedding_chunks).values(**good))
    for bad in (
        {"source_kind": "weather"},
        {"dims": 3},
        {"vector": b"\x00" * 7},
        {"text_digest": "not-a-digest"},
        {"project_id": "not_a_project"},
        {"locator": [1, 2]},
        {"chunk_no": -1},
        {"model": "bad model name"},
        {"principal_id": "nobody"},
    ):
        with pytest.raises(IntegrityError), migrated_engine.begin() as connection:
            connection.execute(
                insert(embedding_chunks).values(**{**good, "source_id": "tsk_y", **bad})
            )
    with migrated_engine.begin() as connection:
        assert connection.execute(select(func.count()).select_from(embedding_chunks)).scalar() == 1


def test_a_current_transcript_is_indexed_between_utterances_with_locators(
    world: MeetingWorld,
) -> None:
    meeting = world.meeting()
    world.attach(meeting, world.put("lmr/transcript.md", V1_ONE), V1_ONE)
    sweep = sweeper(world.engine, FakeModel())
    sweep.sweep(world.mine)
    [first] = world.transcripts(meeting)
    with world.engine.begin() as connection:
        stored = connection.execute(
            select(embedding_chunks).where(embedding_chunks.c.source_kind == "meeting_transcript")
        ).all()
    [row] = stored
    text = first["content_text"]
    assert row.source_id == first["transcript_id"] and row.source_version == "1"
    assert row.item_time == datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    assert row.locator == {
        "start_char": text.index("[00:00:01]"),
        "end_char": len(text.rstrip()),
        "start_seconds": 1,
        "end_seconds": 9,
    }
    assert (
        row.text_digest
        == hashlib.sha256(
            text[row.locator["start_char"] : row.locator["end_char"]].encode()
        ).hexdigest()
    )

    # A new current version replaces the superseded one's rows.
    world.attach(meeting, world.put("lmr/transcript-2.md", V1_TWO), V1_TWO)
    report = sweep.sweep(world.mine)
    assert report.counts["sources_removed"] == 1
    _, second = world.transcripts(meeting)
    with world.engine.begin() as connection:
        kept = connection.execute(
            select(embedding_chunks.c.source_id, embedding_chunks.c.source_version).where(
                embedding_chunks.c.source_kind == "meeting_transcript"
            )
        ).all()
    assert [tuple(row) for row in kept] == [(second["transcript_id"], "2")]
    # Another Principal's sweep reads none of it and removes none of it.
    sweeper(world.engine, FakeModel()).sweep(world.theirs)
    theirs = rows(world.engine, world.theirs)
    assert all(kind != "meeting_transcript" for kind, _, _, _ in theirs)
    assert (
        "meeting_transcript",
        second["transcript_id"],
        "2",
        0,
    ) in rows(world.engine, world.mine)


def test_the_capture_gate_deletes_gated_rows_when_off_and_reads_them_when_on(
    migrated_engine: Engine,
) -> None:
    """P00-OD-006: captures and assertions are indexed only when the owner opts in."""
    _place(migrated_engine, "cap_lmrgate0001", _unit(1, 0), kind=SemanticSourceKind.CAPTURE)
    _place(
        migrated_engine,
        "kas_lmrgate0001",
        _unit(0, 1),
        kind=SemanticSourceKind.KNOWLEDGE_ASSERTION,
        model="other:model",
    )
    # On: the gated kinds are read like any other. No such capture exists, so its
    # row goes as vanished, by the ordinary path, not by the gate.
    on = sweeper(migrated_engine, FakeModel(), index_captures=True).sweep(PRINCIPAL_A)
    assert "gated_chunks_removed" not in on.counts
    assert on.counts["sources_removed"] >= 1
    remaining = {kind for kind, _, _, _ in rows(migrated_engine, PRINCIPAL_A)}
    assert "knowledge_assertion" in remaining  # another model's row: not this sweep's
    _place(migrated_engine, "kept_task", _unit(1, 1))
    # Off (the default), even with the model asleep: every gated row goes, any model,
    # and nothing else is touched.
    asleep = FakeModel()
    asleep.up = False
    off = sweeper(migrated_engine, asleep).sweep(PRINCIPAL_A)
    assert off.counts == {"gated_chunks_removed": 1, "skipped_unavailable": 1}
    remaining = {kind for kind, _, _, _ in rows(migrated_engine, PRINCIPAL_A)}
    assert remaining.isdisjoint({"capture", "knowledge_assertion"})
    assert "task" in remaining
