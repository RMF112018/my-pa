"""WP-PDI-16: statement budgets of the association-screened reads (R2, R4, N6). SYNTHETIC.

* R2: a page whose top rows are all `unrelated` reads them in growing keyset
  batches (`FILL_BATCH_GROWTH`), so a run of hidden rows costs a few ranked
  statements, never one per `limit + 1` rows.
* R4: `changes.counts` with an `unrelated` decision is the SQL count minus the
  SQL count of the hidden items' events: a constant number of statements on a
  12,000-item diff, and the right counts.
* N6: `association_status` counts the undecided current items in bulk: a
  constant number of statements at 12,000 items.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Final

import pytest
from sqlalchemy import event

from my_pa.application.project_document_association_policy import association_status
from my_pa.application.project_document_reads import ChangesRequest, SearchRequest
from my_pa.domain.project_documents.association import DecidedBy, Scope
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from tests.database.test_project_document_associations import A, U, _call, _decide
from tests.database.test_project_document_reads import INDEX
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Item, two_libraries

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
