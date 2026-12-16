"""WP-PDI-16 corrective cycle 1 (F3): broad-query latency on a large SYNTHETIC corpus.

Not collected by default (the file name does not match `test_*.py`); run it
explicitly, at the base and at the head, with the same corpus:

    PDI16_LATENCY_OUT=/tmp/x.json pytest -q tests/database/pdi_latency_probe.py

The corpus is generated deterministically: `DOCUMENTS` documents in `FOLDERS`
folders, `PASSAGES` passages of about `CHARS` characters each, drawn from a
small construction vocabulary, so the broad queries (`pump control`, `conduit`)
match most passages and the ranked lexical query does real work. A share of the
names carry revision tokens (sibling lookups are part of the cost). It uses only
helpers that exist at the base, so the same file measures both commits.
"""

from __future__ import annotations

import json
import os
import random
import statistics
import time
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.project_document_reads import ContentSearchRequest
from tests.database.test_project_document_associations import _call
from tests.database.test_project_document_reads import CONTENT, INDEX
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_documents import Scene
from tests.pdi_publication_samples import Item, two_libraries

pytestmark = pytest.mark.database

DOCUMENTS: Final = int(os.environ.get("PDI16_LATENCY_DOCUMENTS", "1000"))
PASSAGES: Final = 3
CHARS: Final = 4000
FOLDERS: Final = 20
RUNS: Final = int(os.environ.get("PDI16_LATENCY_RUNS", "7"))

WORDS: Final = [
    "pump",
    "control",
    "conduit",
    "valve",
    "panel",
    "feeder",
    "slab",
    "footing",
    "rebar",
    "formwork",
    "drywall",
    "ceiling",
    "duct",
    "damper",
    "chiller",
    "boiler",
    "sprinkler",
    "riser",
    "alarm",
    "door",
    "frame",
    "hardware",
    "glazing",
    "curtain",
    "wall",
    "roofing",
    "membrane",
    "flashing",
    "drain",
    "inlet",
    "grading",
    "paving",
    "curb",
    "sidewalk",
    "fence",
    "gate",
    "survey",
    "layout",
    "elevation",
    "section",
    "detail",
    "schedule",
    "submittal",
    "review",
    "comment",
    "response",
    "approved",
    "revised",
    "issued",
    "contractor",
    "owner",
    "architect",
    "engineer",
    "inspector",
    "permit",
    "testing",
    "balancing",
    "startup",
    "commissioning",
    "closeout",
    "the",
    "a",
    "of",
    "and",
    "to",
    "in",
    "for",
    "on",
    "with",
    "by",
    "at",
    "from",
    "is",
    "are",
    "was",
    "be",
    "shall",
    "will",
    "per",
    "as",
]

QUERIES: Final = tuple(
    os.environ.get(
        "PDI16_LATENCY_QUERIES", "pump control|conduit|valve schedule submittal|chiller startup"
    ).split("|")
)


def _text(rng: random.Random) -> str:
    words: list[str] = []
    size = 0
    while size < CHARS:
        word = rng.choice(WORDS)
        words.append(word)
        size += len(word) + 1
    return " ".join(words)


def _documents() -> list[tuple[Item, tuple[tuple[str, str], ...]]]:
    rng = random.Random(16)  # noqa: S311 - a reproducible synthetic corpus
    found: list[tuple[Item, tuple[tuple[str, str], ...]]] = []
    for n in range(DOCUMENTS):
        folder = f"Team/Area {n % FOLDERS:02d}"
        name = f"Sheet M-{n:04d} Rev {1 + n % 3}.pdf" if n % 4 == 0 else f"Record {n:04d}.pdf"
        passages = tuple((f"page:{page}", _text(rng)) for page in range(1, PASSAGES + 1))
        found.append((Item(f"D-{n:04d}", f"{folder}/{name}", f"etag-d{n:04d}"), passages))
    return found


def _corpus(scene: Scene) -> None:
    project = scene.project
    documents = _documents()
    folders = tuple(
        Item(f"F-{n:02d}", f"Team/Area {n:02d}", f"etag-f{n:02d}", kind="folder")
        for n in range(FOLDERS)
    )
    idx = project.index(
        two_libraries((*folders, *(item for item, _ in documents)), ()),
        observed="2026-12-01T00:00:00Z",
    )
    project.point(INDEX, idx)
    objects = [
        project.content_object("Team", item.item_id, item.etag, passages)
        for item, passages in documents
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))
    scene.register(enable=(INDEX, CONTENT))
    assert scene.settle()["index_admitted"] == 1


def _timed(scene: Scene, query: str, cursor: str | None = None) -> tuple[float, dict[str, Any]]:
    request = ContentSearchRequest.build(
        project_id=scene.project_id, query=query, limit=10, cursor=cursor
    )
    start = time.perf_counter()
    found: dict[str, Any] = _call(scene, "content_search", request)
    return (time.perf_counter() - start) * 1000, found


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]


def test_broad_query_latency(scene: Scene) -> None:
    _corpus(scene)
    analyzed = bool(os.environ.get("PDI16_LATENCY_ANALYZE"))
    if analyzed:
        # Planner statistics, as autovacuum keeps them in production.
        with scene.engine.begin() as connection:
            connection.exec_driver_sql("ANALYZE")
    report: dict[str, Any] = {
        "documents": DOCUMENTS,
        "passages": DOCUMENTS * PASSAGES,
        "analyzed": analyzed,
    }
    for query in QUERIES:
        _timed(scene, query)  # warm
        first: list[float] = []
        second: list[float] = []
        for _ in range(RUNS):
            elapsed, page = _timed(scene, query)
            first.append(elapsed)
            assert page["hits"], (query, page["explanation"])
            if page["next_cursor"]:
                elapsed, _ = _timed(scene, query, page["next_cursor"])
                second.append(elapsed)
        report[query] = {
            "page1": {"median": round(statistics.median(first), 1), "p95": round(_p95(first), 1)},
            "page2": (
                {"median": round(statistics.median(second), 1), "p95": round(_p95(second), 1)}
                if second
                else None
            ),
        }
    if os.environ.get("PDI16_LATENCY_PROFILE"):
        import cProfile
        import pstats

        profiler = cProfile.Profile()
        profiler.enable()
        _timed(scene, QUERIES[0])
        profiler.disable()
        stats = pstats.Stats(profiler).sort_stats("cumulative")
        stats.print_stats(35)
        stats.print_callees("_rerank|_revision_status|_load_roles")
    if os.environ.get("PDI16_LATENCY_EXPLAIN"):
        _explain_slowest(scene, QUERIES[0])
    out = os.environ.get("PDI16_LATENCY_OUT")
    if out:
        Path(out).write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))


def _explain_slowest(scene: Scene, query: str) -> None:
    """The plan of the slowest statement of one page (`EXPLAIN ANALYZE`)."""
    import time

    from sqlalchemy import event

    seen: list[tuple[float, str, object]] = []
    started: dict[int, float] = {}

    def before(*args: object) -> None:
        started[id(args[1])] = time.perf_counter()

    def after(*args: object) -> None:
        cursor, statement, params = args[1], str(args[2]), args[3]
        seen.append((time.perf_counter() - started.pop(id(cursor), 0.0), statement, params))

    event.listen(scene.engine, "before_cursor_execute", before)
    event.listen(scene.engine, "after_cursor_execute", after)
    try:
        _timed(scene, query)
    finally:
        event.remove(scene.engine, "before_cursor_execute", before)
        event.remove(scene.engine, "after_cursor_execute", after)
    seen.sort(key=lambda entry: -entry[0])
    for elapsed, statement, _ in seen[:4]:
        print(f"STATEMENT {elapsed * 1000:.0f} ms: {statement[:160]!r}")
    _, statement, params = seen[0]
    with scene.engine.connect() as connection:
        raw = connection.connection.driver_connection
        assert raw is not None
        with raw.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + statement, params)
            for (line,) in cursor.fetchall()[:60]:
                print("PLAN", line)
