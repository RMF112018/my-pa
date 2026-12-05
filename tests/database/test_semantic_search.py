"""WP-LMR-2: `knowledge.semantic_search` against a live server.

The `database` tier, on a disposable head-migrated clone, with the deterministic
fake model of the WP-LMR-1 tests (no runtime needed). Every call goes through
`normalize` and `ApplicationService.invoke` on the production unit of work, the
production index reader (`bootstrap.local_model.index_reader`) and the production
repository, so the per-kind admission, the SQL prefilter, best-per-source, the
snippet rebuilt from the current source, the stale drop, `unavailable` and the
audit row the revision admits are the production code's. Plus `nearest()` over
25,000 chunks of 1,024 dimensions. Every identifier and text here is synthetic.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from sqlalchemy import Engine, insert, select, update

from my_pa.adapters.normalization import normalize
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.local_model import index_reader
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.search.semantic_sources import CHUNKING_VERSION, SemanticSourceKind
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository, pack_vector
from my_pa.infrastructure.persistence.tables import audit_events, embedding_chunks, tasks
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document
from tests.database.test_embedding_chunks import (
    MODEL,
    FakeModel,
    _place,
    _unit,
    seed_task,
    sweeper,
)
from tests.database.test_knowledge_assertion_repository import KnowledgeRuntime, new_principal
from tests.security.test_knowledge_assertion_disclosure import link, seed_external, seed_profile

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 5, 15, tzinfo=UTC)
SEARCH: Final = "knowledge.semantic_search"
CLIENT: Final = "synthetic-remote-client"
TASK_TEXT: Final = "Order the tower crane\n\nLead time six weeks"


@dataclass
class World:
    engine: Engine
    audit_engine: Engine
    mine: str
    model: FakeModel

    def service(self, *, composed: bool = True) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            communications_enabled=True,
            local_model=self.model if composed else None,
            local_model_embed_model=MODEL,
            semantic_index=index_reader(self.engine) if composed else None,
        )

    def call(
        self,
        payload: dict[str, Any],
        *,
        grants: frozenset[tuple[Capability, Purpose | None]] | None = None,
        composed: bool = True,
    ) -> ResponseEnvelope:
        principal = Principal(self.mine, PrincipalKind.OPERATOR, authenticated=True)
        capability = Capability(SEARCH)
        metadata, command = normalize(SEARCH, document(capability, self.mine, payload))
        service = self.service(composed=composed)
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

    def ok(self, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        envelope = self.call(payload, **kwargs)
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result


@pytest.fixture
def world(disposable_database: str) -> Iterator[World]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    try:
        with engine.begin() as connection:
            mine = _insert_partition(connection).principal.principal_id
        yield World(engine, audit_engine, mine, FakeModel())
    finally:
        engine.dispose()
        audit_engine.dispose()


def _seed_and_index(world: World) -> tuple[str, str]:
    crane = seed_task(world.engine, world.mine, "Order the tower crane", "Lead time six weeks")
    fence = seed_task(world.engine, world.mine, "Temporary fence", "Along the north road")
    sweeper(world.engine, world.model).sweep(world.mine)
    return crane, fence


def test_a_local_search_answers_the_closest_source_with_its_snippet_and_is_audited(
    world: World,
) -> None:
    crane, fence = _seed_and_index(world)
    world.model.texts.clear()

    envelope = world.call({"query": TASK_TEXT, "source_kinds": ["task"], "limit": 5})
    assert envelope.error is None, envelope.error
    canonical = envelope.to_canonical_dict()
    # A ranking is derived from the source, never the source itself.
    assert canonical["disclosure"]["trust"]["level"] == "source_bound_derived"
    result = canonical["result"]

    assert world.model.texts == [TASK_TEXT]  # the query is embedded raw, as indexed
    assert result["searched_kinds"] == ["task"]
    assert result["excluded_kinds"] == []
    assert result["stale_dropped"] == 0
    assert result["model"] == MODEL
    [top, second] = result["hits"]
    assert top["source_id"] == crane and top["source_kind"] == "task"
    assert top["snippet"] == "Order the tower crane Lead time six weeks"
    assert top["score"] == pytest.approx(1.0, abs=1e-4)
    assert top["chunk_no"] == 0
    assert top["derived"] is False
    assert second["source_id"] == fence
    with world.audit_engine.begin() as connection:
        audited = connection.execute(
            select(audit_events.c.capability, audit_events.c.purpose).where(
                audit_events.c.capability == SEARCH
            )
        ).all()
    assert [(row.capability, row.purpose) for row in audited] == [(SEARCH, "semantic_search_read")]


def test_a_source_edited_since_it_was_indexed_is_dropped_not_shown(world: World) -> None:
    crane, fence = _seed_and_index(world)
    with world.engine.begin() as connection:
        connection.execute(
            update(tasks)
            .where(tasks.c.task_id == crane)
            .values(title="Cancel the tower crane", version=2)
        )

    result = world.ok({"query": TASK_TEXT, "source_kinds": ["task"]})

    assert [hit["source_id"] for hit in result["hits"]] == [fence]
    assert result["stale_dropped"] == 1
    assert all("tower crane" not in hit["snippet"] for hit in result["hits"])


def test_a_remote_caller_searches_only_the_kinds_it_may_read(world: World) -> None:
    crane, _fence = _seed_and_index(world)
    search = (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ)

    bare = world.ok({"query": TASK_TEXT}, grants=frozenset({search}))
    assert bare["hits"] == []
    assert bare["searched_kinds"] == []
    assert {"source_kind": "task", "reason": "not_granted"} in bare["excluded_kinds"]

    reader = world.ok(
        {"query": TASK_TEXT},
        grants=frozenset({search, (Capability.TASKS_READ, Purpose.TASK_READ)}),
    )
    assert reader["searched_kinds"] == ["task"]
    assert reader["hits"][0]["source_id"] == crane


def test_a_remote_caller_without_the_search_grant_is_unsupported(world: World) -> None:
    _seed_and_index(world)
    envelope = world.call(
        {"query": TASK_TEXT}, grants=frozenset({(Capability.TASKS_READ, Purpose.TASK_READ)})
    )
    assert envelope.error is not None
    assert envelope.error.code.value in {"unsupported", "denied"}


def test_no_local_model_is_unavailable_pointing_at_keyword_search(world: World) -> None:
    _seed_and_index(world)
    for envelope in (
        world.call({"query": TASK_TEXT}, composed=False),
        _asleep(world),
    ):
        assert envelope.error is not None
        error = envelope.to_canonical_dict()["error"]
        assert error["code"] == "unavailable"
        assert error["safe_details"] == ["local_model", "use_keyword_search"]


def _asleep(world: World) -> ResponseEnvelope:
    world.model.up = False
    try:
        return world.call({"query": TASK_TEXT})
    finally:
        world.model.up = True


def test_nearest_best_per_source_ranks_sources_by_their_best_chunk(
    migrated_engine: Engine,
) -> None:
    _place(migrated_engine, "single", _unit(1, 0.3, 0))
    principal = "prn_lmrindexaaaa0001"
    with migrated_engine.begin() as connection:
        # One source with two chunks: its best chunk outranks "single".
        for chunk_no, vector in ((0, _unit(0, 1, 0)), (1, _unit(1, 0.05, 0))):
            connection.execute(
                insert(embedding_chunks).values(
                    principal_id=principal,
                    source_kind="task",
                    source_id="double",
                    source_version="1",
                    chunk_no=chunk_no,
                    model=MODEL,
                    dims=3,
                    vector=pack_vector(vector),
                    text_digest="0" * 64,
                    derived=False,
                    chunking_version=CHUNKING_VERSION,
                    created_at=NOW,
                )
            )
        repository = SqlChunkRepository(connection)
        query = _unit(1, 0, 0)
        kinds = [SemanticSourceKind.TASK]
        plain = repository.nearest(principal, query, model=MODEL, source_kinds=kinds, limit=2)
        best = repository.nearest(
            principal, query, model=MODEL, source_kinds=kinds, limit=2, best_per_source=True
        )
    assert [(hit.source_id, hit.chunk_no) for hit in plain] == [("double", 1), ("single", 0)]
    assert [(hit.source_id, hit.chunk_no) for hit in best] == [("double", 1), ("single", 0)]
    assert best[0].text_digest == "0" * 64
    with migrated_engine.begin() as connection:
        three = SqlChunkRepository(connection).nearest(
            principal, query, model=MODEL, source_kinds=kinds, limit=3, best_per_source=True
        )
    assert [hit.source_id for hit in three] == ["double", "single"]


def test_nearest_over_25000_chunks_of_1024_dimensions_stays_bounded(
    migrated_engine: Engine,
) -> None:
    """The design target is < 2 s (about 0.8 s measured on the NAS); shared CI runners
    have measured 2.5 s, so the guard is a 5 s ceiling that still catches a regression
    to per-row SQL or an unfiltered scan."""
    principal = "prn_lmrperfaaaa0001"
    dims = 1024
    kinds = list(SemanticSourceKind)
    with migrated_engine.begin() as connection:
        batch: list[dict[str, object]] = []
        for number in range(25_000):
            vector = [((number * 7 + i * 13) % 97) / 97.0 + 0.01 for i in range(dims)]
            batch.append(
                {
                    "principal_id": principal,
                    "source_kind": kinds[number % 12].value,
                    "source_id": f"src{number // 3}",
                    "source_version": "1",
                    "chunk_no": number % 3,
                    "model": MODEL,
                    "dims": dims,
                    "vector": pack_vector(vector),
                    "text_digest": "0" * 64,
                    "derived": False,
                    "chunking_version": CHUNKING_VERSION,
                    "created_at": NOW,
                }
            )
            if len(batch) == 2_500:
                connection.execute(insert(embedding_chunks), batch)
                batch.clear()
    query = _unit(*([1.0] * dims))
    with migrated_engine.begin() as connection:
        repository = SqlChunkRepository(connection)
        started = time.perf_counter()
        hits = repository.nearest(
            principal, query, model=MODEL, source_kinds=kinds, limit=50, best_per_source=True
        )
        elapsed = time.perf_counter() - started
    assert len(hits) == 50
    assert len({(hit.source_kind, hit.source_id) for hit in hits}) == 50
    assert elapsed < 5.0, f"nearest over 25,000 chunks took {elapsed:.2f} s"


# ---- remote withholding (R6 section 5.2) ------------------------------------------


def _assertion_service(
    engine: Engine, audit_engine: Engine, model: FakeModel
) -> ApplicationService:
    audit = SqlAlchemyAuditSink(audit_engine)
    return ApplicationService(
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
        local_model=model,
        local_model_embed_model=MODEL,
        semantic_index=index_reader(engine),
    )


def test_a_withheld_assertion_is_searched_locally_and_never_remotely(
    disposable_database: str,
) -> None:
    """A `withheld_remote` assertion (restricted evidence linked after it was made) is
    indexed: a local search finds it, a remote one never does -- not as a hit, not as
    a stale drop (the index read filters it), and not by taking a candidate place."""
    runtime = KnowledgeRuntime(disposable_database)
    model = FakeModel()
    try:
        principal = new_principal()
        engine = runtime.engine
        visible = runtime.create(principal, "lmr2-visible", value="Synthetic crane lift north")
        withheld = runtime.create(principal, "lmr2-withheld", value="Synthetic crane lift south")
        profile = seed_profile(engine, principal, origin_system="outlook_mail", key="lmr2")
        evidence = seed_external(
            engine, principal, profile, object_id="lmr2-object", classification="restricted_local"
        )
        link(engine, principal, withheld, evidence)
        sweeper(engine, model, index_captures=True).sweep(principal)
        with engine.begin() as connection:
            indexed = {
                row.source_id
                for row in connection.execute(
                    select(embedding_chunks.c.source_id).where(
                        embedding_chunks.c.principal_id == principal,
                        embedding_chunks.c.source_kind == "knowledge_assertion",
                    )
                )
            }
        assert indexed == {visible["assertion_id"], withheld["assertion_id"]}

        service = _assertion_service(engine, runtime.audit_engine, model)
        principal_ref = Principal(principal, PrincipalKind.OPERATOR, authenticated=True)

        def search(**remote: Any) -> dict[str, Any]:  # noqa: ANN401
            payload = {
                "query": "Synthetic crane lift plan",
                "source_kinds": ["knowledge_assertion"],
            }
            metadata, command = normalize(SEARCH, document(Capability(SEARCH), principal, payload))
            envelope = service.invoke(metadata, command, principal=principal_ref, **remote)
            assert envelope.error is None, envelope.error
            result = envelope.to_canonical_dict()["result"]
            assert isinstance(result, dict)
            return result

        local = search()
        assert {hit["source_id"] for hit in local["hits"]} == indexed
        assert local["stale_dropped"] == 0

        remote = search(
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=frozenset(
                {
                    (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ),
                    (Capability.KNOWLEDGE_ASSERTIONS_READ, Purpose.KNOWLEDGE_ASSERTION_READ),
                }
            ),
            authenticated_client_id=CLIENT,
        )
        assert remote["searched_kinds"] == ["knowledge_assertion"]
        assert [hit["source_id"] for hit in remote["hits"]] == [visible["assertion_id"]]
        assert remote["stale_dropped"] == 0
    finally:
        runtime.close()


def test_equal_scores_at_the_cutoff_are_decided_by_kind_source_and_chunk(
    migrated_engine: Engine,
) -> None:
    principal = "prn_lmrtieaaaa0001"
    vector = _unit(1, 0, 0)
    with migrated_engine.begin() as connection:
        # Inserted in the reverse of the expected order, so insertion order cannot win.
        for kind, source_id in (("task", "tie-b"), ("task", "tie-a"), ("constraint", "tie-z")):
            connection.execute(
                insert(embedding_chunks).values(
                    principal_id=principal,
                    source_kind=kind,
                    source_id=source_id,
                    source_version="1",
                    chunk_no=0,
                    model=MODEL,
                    dims=3,
                    vector=pack_vector(vector),
                    text_digest="0" * 64,
                    derived=False,
                    chunking_version=CHUNKING_VERSION,
                    created_at=NOW,
                )
            )
        repository = SqlChunkRepository(connection)
        kinds = [SemanticSourceKind.TASK, SemanticSourceKind.CONSTRAINT]
        picks = [
            [
                (hit.source_kind, hit.source_id)
                for hit in repository.nearest(
                    principal,
                    vector,
                    model=MODEL,
                    source_kinds=kinds,
                    limit=limit,
                    best_per_source=True,
                )
            ]
            for limit in (1, 2, 3)
        ]
    assert picks == [
        [("constraint", "tie-z")],
        [("constraint", "tie-z"), ("task", "tie-a")],
        [("constraint", "tie-z"), ("task", "tie-a"), ("task", "tie-b")],
    ]
