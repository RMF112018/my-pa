"""WP-PDI-16: statement budgets of the association-screened reads (R2, R4, N6). SYNTHETIC.

* R2: a page whose top rows are all `unrelated` reads them in growing keyset
  batches (`FILL_BATCH_GROWTH`), so a run of hidden rows costs a few ranked
  statements, never one per `limit + 1` rows.
* R4: `changes.counts` with an `unrelated` decision is the SQL count minus the
  SQL count of the hidden items' events: a constant number of statements on a
  12,000-item diff, and the right counts.
* N6: `association_status` counts the undecided current items in bulk: a
  constant number of statements at 12,000 items.
* cc2 RR-1: the revision-family read of a `content_search` follows the pool, not
  the project: with the same hits, its statements and the projection rows it
  reads are the same at 1,000 and at 12,000 items, every name carrying a
  revision token.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Final

import pytest
from sqlalchemy import event

from my_pa.application.project_document_association_policy import association_status
from my_pa.application.project_document_reads import (
    ChangesRequest,
    ContentSearchRequest,
    SearchRequest,
)
from my_pa.domain.project_documents.association import DecidedBy, Scope
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from tests.database.test_project_document_associations import A, U, _call, _decide
from tests.database.test_project_document_reads import CONTENT, ENRICHMENT, INDEX
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Enrichment, Item, two_libraries

pytestmark = pytest.mark.database

LARGE: Final = 12_000


@contextmanager
def _statements(scene: Scene) -> Iterator[list[str]]:
    seen: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:  # noqa: ANN401
        seen.append(statement)

    event.listen(scene.engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(scene.engine, "before_cursor_execute", record)


def _publish(scene: Scene, items: tuple[Item, ...], observed: str) -> None:
    scene.project.point(INDEX, scene.project.index(two_libraries(items, ()), observed=observed))


def test_a_run_of_hidden_top_rows_costs_a_few_growing_batches(scene: Scene) -> None:
    hidden = tuple(
        Item(f"H-{n:03d}", f"Team/Hidden/Note {n:03d}.pdf", f"etag-h{n}") for n in range(60)
    )
    shown = (Item("V-1", "Team/Shown/Note visible.pdf", "etag-v1"),)
    _publish(scene, hidden + shown, "2026-12-01T00:00:00Z")
    scene.register(enable=(INDEX,))
    assert scene.settle()["index_admitted"] == 1
    _decide(
        scene,
        None,
        A.UNRELATED,
        U.NONE,
        scope=Scope.PATH_RULE,
        prefix="Team/Hidden",
        decided_by=DecidedBy.RULE,
    )
    request = SearchRequest.build(project_id=scene.project_id, query="note", limit=1)
    with _statements(scene) as seen:
        answer = _call(scene, "search", request)
    assert [hit["item_id"] for hit in answer["hits"]] == ["V-1"]
    ranked = [statement for statement in seen if "ts_rank_cd" in statement]
    # Batches of 2, 8, 32 and 128 rows: four ranked statements (one per
    # `limit + 1` rows would be 31).
    assert len(ranked) <= 4, len(ranked)


def _large(scene: Scene) -> None:
    first = tuple(
        Item(f"I-{n:05d}", f"Team/Bulk/Doc {n:05d}.pdf", f"etag-{n}-a") for n in range(LARGE)
    )
    _publish(scene, first, "2026-12-01T00:00:00Z")
    scene.register(enable=(INDEX,))
    assert scene.settle()["index_admitted"] == 1
    second = tuple(Item(item.item_id, item.path, item.etag[:-1] + "b") for item in first)
    _publish(scene, second, "2026-12-02T00:00:00Z")
    assert scene.settle()["index_admitted"] == 1


def test_visible_change_counts_are_set_based_at_scale(scene: Scene) -> None:
    _large(scene)
    _decide(scene, "I-00007", A.UNRELATED, U.NONE)
    request = ChangesRequest.build(project_id=scene.project_id, limit=5)
    with _statements(scene) as seen:
        answer = _call(scene, "changes", request)
    assert answer["counts"] == {"etag_changed": LARGE - 1}, answer["counts"]
    assert "change_counts_unavailable_association_scan_bounded" not in answer["warnings"]
    # The page itself plus a constant count: never one batch per 200 changed keys.
    assert len(seen) <= 40, len(seen)  # the scan would issue 180+ (60 batches x 3)


def test_association_status_counts_undecided_items_in_bulk(scene: Scene) -> None:
    _large(scene)
    _decide(scene, "I-00007", A.UNRELATED, U.NONE)
    with _statements(scene) as seen, scene.engine.begin() as connection:
        status = association_status(
            SqlProjectDocumentReads(connection), principal_id=PRINCIPAL, project_id=scene.project_id
        )
    current = status["current_items"]
    assert current["total"] == LARGE
    assert current["by_class"] == {"primary": LARGE - 1, "unrelated": 1}
    assert current["defaulted"] == LARGE - 1
    fetched = [statement for statement in seen if "project_document_current" in statement]
    assert len(seen) <= 8 and len(fetched) <= 3, (len(seen), len(fetched))


# --- cc2 RR-1: the revision-family read follows the pool ------------------------------

#: Folders the catalog spreads over, and the hit documents (one per folder).
FOLDERS: Final = 40
HITS: Final = 12


def _family_corpus(scene: Scene, size: int, observed: str) -> None:
    """`size` drawings, every name with a revision token, one sheet per family
    except the hits' (each a `Rev 1`/`Rev 2` pair); only the hits have text."""
    hits = tuple(
        Item(f"P-{n:02d}", f"Team/Area {n:02d}/P-{n:02d} pump control Rev 2.pdf", f"etag-p{n}")
        for n in range(HITS)
    )
    older = tuple(
        Item(f"Q-{n:02d}", f"Team/Area {n:02d}/P-{n:02d} pump control Rev 1.pdf", f"etag-q{n}")
        for n in range(HITS)
    )
    bulk = tuple(
        Item(
            f"B-{n:05d}",
            f"Team/Area {n % FOLDERS:02d}/M-{n:05d} riser Rev {n % 7}.pdf",
            f"etag-b{n}",
        )
        for n in range(size - 2 * HITS)
    )
    project = scene.project
    index = project.index(two_libraries((*hits, *older, *bulk), ()), observed=observed)
    project.point(INDEX, index)
    objects = [
        project.content_object(
            "Team", item.item_id, item.etag, (("page:1", "Pump control sequence."),)
        )
        for item in hits
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=index))


def _touched(scene: Scene, statement: str, parameters: Any, *, seek: bool) -> int:  # noqa: ANN401
    """Projection rows the statement read: PostgreSQL's exact per-transaction
    counters (`pg_stat_xact_user_tables`, sequential plus index tuples). `seek`
    takes the indexed path even where scanning a small projection whole is the
    cheaper plan, so the path itself is measured at both sizes."""
    counted = (
        "SELECT coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0) "
        "FROM pg_stat_xact_user_tables "
        "WHERE schemaname = 'knowledge' AND relname = 'project_document_current'"
    )
    with scene.engine.begin() as connection:
        if seek:
            for method in ("seqscan", "bitmapscan", "hashjoin"):
                connection.exec_driver_sql(f"SET LOCAL enable_{method} = off")
        before = connection.exec_driver_sql(counted).scalar_one()
        connection.exec_driver_sql(statement, parameters).all()
        after = connection.exec_driver_sql(counted).scalar_one()
    return int(after - before)


def _sibling_cost(scene: Scene) -> tuple[int, int, int, dict[str, str]]:
    """Statements of one `content_search`, and the projection rows its sibling
    read touched as planned and on the indexed path."""
    request = ContentSearchRequest.build(
        project_id=scene.project_id, query="pump control", limit=HITS
    )
    with _statements(scene) as seen:
        answer = _call(scene, "content_search", request)
    states = {hit["item_id"]: hit["revision_state"] for hit in answer["hits"]}
    sibling = [statement for statement in seen if "pdi_folder_rows" in statement]
    assert len(sibling) == 1, len(sibling)
    planned = _touched(scene, sibling[0], _SIBLING_PARAMETERS[-1], seek=False)
    sought = _touched(scene, sibling[0], _SIBLING_PARAMETERS[-1], seek=True)
    return len(seen), planned, sought, states


_SIBLING_PARAMETERS: list[Any] = []


@contextmanager
def _sibling_parameters(scene: Scene) -> Iterator[None]:
    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:  # noqa: ANN401
        if "pdi_folder_rows" in statement:
            _SIBLING_PARAMETERS.append(parameters)

    event.listen(scene.engine, "before_cursor_execute", record)
    try:
        yield
    finally:
        event.remove(scene.engine, "before_cursor_execute", record)


def test_the_revision_family_read_follows_the_pool_not_the_project(scene: Scene) -> None:
    costs = []
    for size, observed in ((1_000, "2026-12-01T00:00:00Z"), (LARGE, "2026-12-02T00:00:00Z")):
        _family_corpus(scene, size, observed)
        if size == 1_000:
            scene.register(enable=(INDEX, CONTENT))
        assert scene.settle()["index_admitted"] == 1
        with scene.engine.begin() as connection:
            connection.exec_driver_sql("ANALYZE")
        with _sibling_parameters(scene):
            costs.append(_sibling_cost(scene))
    (small_statements, _, small_rows, small), (large_statements, planned, large_rows, large) = costs
    # The same hits, decided the same way: every hit is the current `Rev 2`.
    assert small == large == {f"P-{n:02d}": "current" for n in range(HITS)}, (small, large)
    assert large_statements == small_statements, (small_statements, large_statements)
    # Two members per hit family on the indexed path, whatever the folder or
    # the project holds; at 12,000 items the planner takes that path itself (at
    # 1,000 hashing the small projection whole may be the cheaper plan).
    assert large_rows == small_rows == 2 * HITS, (small_rows, large_rows)
    assert planned == 2 * HITS, planned


# --- The projection rewrite's plan (WP-PDI-16 A-1) -----------------------------------------

#: Enough items that the quadratic plan shows (the rows a join filter discards
#: grow with the square of this), small enough to run in seconds either way.
PLANNED: Final = 1_500
#: The admission tables whose statistics the rewrite's plan used to depend on.
UNANALYZED: Final = (
    "project_document_observations",
    "project_document_items",
    "project_document_enrichment_rows",
)


def _discarded(plan: dict[str, Any]) -> int:
    """Every row a join filter discarded anywhere in one EXPLAIN (ANALYZE) plan."""
    own = int(plan.get("Rows Removed by Join Filter", 0)) * int(plan.get("Actual Loops", 1))
    return own + sum(_discarded(child) for child in plan.get("Plans", []))


def test_the_projection_rewrite_is_linear_without_statistics(scene: Scene) -> None:
    """A-1: the `project_document_current` rewrite of an admission finds each
    observation's item and enrichment row by its whole key, whatever the planner
    estimates. Autovacuum is off on the admission tables of this clone, so no
    statistics exist (the state of a first large admission), and the plan of the
    real statement is measured, not its wall clock: before the fix the item join
    discarded `PLANNED * (PLANNED - 1)` rows."""
    with scene.engine.begin() as connection:
        for table in UNANALYZED:
            connection.exec_driver_sql(
                f"ALTER TABLE knowledge.{table} SET (autovacuum_enabled = false)"
            )
    plans: list[dict[str, Any]] = []

    def explain(_conn: Any, cursor: Any, statement: str, params: Any, *_: Any) -> None:  # noqa: ANN401
        if statement.lstrip().startswith("INSERT INTO knowledge.project_document_current"):
            cursor.execute("SAVEPOINT a1_plan")
            cursor.execute("EXPLAIN (ANALYZE, FORMAT JSON) " + statement, params)
            plans.append(cursor.fetchone()[0][0]["Plan"])
            cursor.execute("ROLLBACK TO SAVEPOINT a1_plan")

    items = tuple(
        Item(f"I-{n:05d}", f"Team/Bulk/Doc {n:05d}.pdf", f"etag-{n}") for n in range(PLANNED)
    )
    index = scene.project.index(two_libraries(items, ()), observed="2026-12-01T00:00:00Z")
    enriched = {"Team": tuple(Enrichment(item.item_id, item.etag) for item in items)}
    scene.project.point(INDEX, index)
    scene.project.point(
        ENRICHMENT,
        scene.project.enrichment(enriched, dependency=index, observed="2026-12-01T00:00:00Z"),
    )
    scene.register(enable=(INDEX, ENRICHMENT))
    event.listen(scene.engine, "before_cursor_execute", explain)
    try:
        report = scene.settle()
    finally:
        event.remove(scene.engine, "before_cursor_execute", explain)
    assert report["index_admitted"] == 1, report
    assert plans, "the rewrite was not observed"
    with scene.engine.connect() as connection:
        analyzed = connection.exec_driver_sql(
            "SELECT count(*) FROM pg_stat_user_tables WHERE schemaname = 'knowledge' "
            "AND relname = ANY(%(t)s) AND (last_analyze IS NOT NULL "
            "OR last_autoanalyze IS NOT NULL)",
            {"t": list(UNANALYZED)},
        ).scalar_one()
        enriched_rows = connection.exec_driver_sql(
            "SELECT count(*) FROM knowledge.project_document_current "
            "WHERE project_id = %(p)s AND enrichment_admission_id IS NOT NULL",
            {"p": scene.project_id},
        ).scalar_one()
    assert analyzed == 0  # the condition under test held
    assert enriched_rows == PLANNED  # the enrichment join is exercised too
    for plan in plans:
        assert plan["Actual Rows"] == 0  # an INSERT node
        assert _discarded(plan) <= PLANNED, _discarded(plan)
    assert max(plan["Plans"][0]["Actual Rows"] for plan in plans) == PLANNED
