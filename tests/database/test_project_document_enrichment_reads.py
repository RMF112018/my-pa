"""EIX-2: the enrichment reads against a live server (PDI 7f).

The `database` tier, on a disposable head-migrated clone: the WP-PDI-10 world (a
real admission, a synthetic mirror, the real mirror and extraction passes), the
real EIX-1 enrichment pass with a scripted local-model port, then the register,
corpus search, facts and document reads through `SqlProjectDocumentRegister`.
Facts are planted straight into `pdi_enrichment_facts` for the job the pass
stored, so ranking, filters and paging are exact. Then the revision
(`3f2f8e7a54d9`): the admitted names and the refusing downgrade. Every name, id,
path and byte is SYNTHETIC.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from typing import Any, Final

import pytest
from alembic import command
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.exc import DBAPIError

from my_pa.application.errors import ConflictError, NotFoundError
from my_pa.application.project_document_register import (
    CorpusSearchRequest,
    DocumentRequest,
    FactsRequest,
    ProjectDocumentRegisterReads,
    RegisterRequest,
)
from my_pa.domain.project_documents.enrichment_reads import (
    ENRICHMENT_LABEL,
    TRUST,
    ServingPolicy,
)
from my_pa.infrastructure.persistence.project_document_enrichment import (
    SqlProjectDocumentEnrichmentStore,
)
from my_pa.infrastructure.persistence.project_document_register import (
    SqlProjectDocumentRegister,
)
from my_pa.infrastructure.persistence.tables import (
    pdi_enrichment_facts,
    pdi_enrichment_jobs,
)
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)
from tests.database.test_project_document_enrichment import EWorld
from tests.database.test_project_document_enrichment import eworld as eworld
from tests.database.test_project_document_extraction import xworld as xworld
from tests.database.test_project_document_native_roots import _config
from tests.database.test_project_document_native_roots import empty_engine as empty_engine
from tests.database.test_project_documents import OTHER, PRINCIPAL

pytestmark = pytest.mark.database

REVISION: Final = "3f2f8e7a54d9"
PARENT: Final = "c7e4a1d9b263"
NAMES: Final = frozenset({"project_documents.facts", "project_documents.document"})


def _reads(
    engine: Engine,
    principal: str = PRINCIPAL,
    *,
    enabled: bool = True,
    serving: ServingPolicy | None = None,
) -> tuple[Any, ProjectDocumentRegisterReads]:
    """EIX-2's reads under every serving gate open (they stay the earlier controls);
    EIX-1b's gate tests pass a policy."""
    connection = engine.connect()
    return connection, ProjectDocumentRegisterReads(
        SqlProjectDocumentRegister(connection),
        principal_id=principal,
        enrichment_enabled=enabled,
        grants=(("project_documents.facts", "project_documents_read"),),
        serving=serving if serving is not None else ServingPolicy.everything(),
    )


def _call(engine: Engine, read: str, request: Any, **options: Any) -> Any:  # noqa: ANN401
    connection, reads = _reads(engine, **options)
    try:
        return getattr(reads, read)(request)
    finally:
        connection.close()


def _jobs(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(
            select(pdi_enrichment_jobs).order_by(
                pdi_enrichment_jobs.c.sha256, pdi_enrichment_jobs.c.extractor_id
            )
        ).all()
    return [dict(row._mapping) for row in rows]


_KEY: Final = (
    "principal_id",
    "project_id",
    "sha256",
    "extractor_id",
    "extractor_version",
    "enricher_id",
    "enricher_version",
)


def _hex(*parts: object) -> str:
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:32]


def _plant(
    engine: Engine,
    job: dict[str, Any],
    facts: list[dict[str, Any]],
) -> None:
    """Replace the job's stored facts with `facts` (ordinal = position)."""
    key = {name: job[name] for name in _KEY}
    rows = []
    for ordinal, fact in enumerate(facts, 1):
        value = fact.get("value", f"value {ordinal}")
        subject = fact.get("subject", f"subject {ordinal}")
        rows.append(
            {
                **key,
                "fact_id": _hex(job["sha256"], ordinal, value),
                "ordinal": ordinal,
                "kind": fact.get("kind", "other"),
                "subject": subject,
                "value": value,
                "unit": None,
                "date": fact.get("date"),
                "condition": fact.get("condition"),
                "modality": "stated",
                "polarity": "affirmed",
                "conflict_group": fact.get("group"),
                "evidence": [
                    {
                        "passage": 1,
                        "locator": fact.get("locator", "page 1"),
                        "start": 0,
                        "end": len(value),
                        "quote": f"{subject}: {value}",
                    }
                ],
                "method": "local_model",
                "model_name": "synthetic-judge:1b",
                "prompt_version": "pdi-enrich-prompt-v1",
            }
        )
    with engine.begin() as connection:
        connection.execute(
            delete(pdi_enrichment_facts).where(
                *(pdi_enrichment_facts.c[name] == key[name] for name in _KEY)
            )
        )
        if rows:
            connection.execute(pdi_enrichment_facts.insert(), rows)


def _records(engine: Engine, project_id: str, **options: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    out: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        page = _call(
            engine,
            "register",
            RegisterRequest.build(project_id=project_id, limit=3, cursor=cursor),
            **options,
        )
        out.extend(page["records"])
        cursor = page["next_cursor"]
        if cursor is None:
            return out


def _enriched_world(eworld: EWorld) -> tuple[Engine, str, list[dict[str, Any]]]:
    eworld.run()
    jobs = _jobs(eworld.engine)
    assert len(jobs) >= 2, "the synthetic world enriches several documents"
    return eworld.engine, eworld.x.world.project_id, jobs


def _record_of(records: list[dict[str, Any]], job: dict[str, Any]) -> dict[str, Any]:
    found = [
        r
        for r in records
        if r["sha256"] == job["sha256"] and r["extraction"]["extractor_id"] == job["extractor_id"]
    ]
    assert found, job["sha256"]
    return found[0]


# --- the register ----------------------------------------------------------------------


def test_the_register_joins_each_files_current_enrichment(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(
        engine,
        jobs[0],
        [{"kind": "other", "subject": f"Item {n}", "value": f"V{n}"} for n in range(1, 14)]
        + [{"kind": "identifier", "subject": "Spec section", "value": "03 30 00"}],
    )
    records = _records(engine, project_id, enabled=False)
    enriched = [r for r in records if r["enrichment"]["status"] == "enriched"]
    assert len(enriched) >= len(jobs) - 1 > 0
    for record in records:
        block = record["enrichment"]
        assert block["status"] in {"enriched", "off", "stale", "empty"}
        if block["status"] == "off":
            assert block["summary"] is None and block["facts"] == []
    first = _record_of(records, jobs[0])["enrichment"]
    assert first["summary"] == jobs[0]["summary_text"]
    assert first["summary_scope"].startswith("Based on 100% of ")
    assert first["topics"] == ["synthetic"]
    assert first["fact_count"] == 14 and len(first["facts"]) == 12
    assert first["facts"][0]["kind"] == "identifier" and first["facts"][0]["value"] == "03 30 00"
    assert first["facts"][0]["citation"].endswith(", page 1")
    assert first["label"] == ENRICHMENT_LABEL
    assert first["coverage"]["complete"] is True
    # The classification summary key is unchanged beside the new block.
    assert "summary" in _record_of(records, jobs[0])["classification"]
    # The repository itself bounds each file's facts (the SQL window), not only the domain.
    key = (jobs[0]["sha256"], jobs[0]["extractor_id"], jobs[0]["extractor_version"])
    with engine.connect() as connection:
        top = SqlProjectDocumentRegister(connection).top_facts(PRINCIPAL, project_id, [key], 3)
    assert [fact.value for fact in top[key]] == ["03 30 00", "V1", "V2"]


def test_a_stale_input_marker_hides_every_enrichment_field(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(engine, jobs[0], [{"kind": "identifier", "subject": "Sheet", "value": "S-501"}])
    with engine.begin() as connection:
        connection.execute(
            update(pdi_enrichment_jobs)
            .where(*(pdi_enrichment_jobs.c[name] == jobs[0][name] for name in _KEY))
            .values(input_marker="content:999")
        )
    block = _record_of(_records(engine, project_id), jobs[0])["enrichment"]
    assert block["status"] == "stale"
    assert block["summary"] is None and block["summary_scope"] is None
    assert block["facts"] == [] and block["topics"] == [] and block["fact_count"] == 0
    facts = _call(engine, "facts", FactsRequest.build(project_id=project_id, query="S-501"))
    assert facts["facts"] == []
    record = _record_of(_records(engine, project_id), jobs[0])
    document = _call(
        engine,
        "document",
        DocumentRequest.build(
            project_id=project_id, drive_id=record["drive_id"], path=record["path"]
        ),
    )
    assert document["enrichment"]["status"] == "stale"
    assert document["enrichment"]["summary"] is None and document["enrichment"]["facts"] == []


def test_a_changed_observation_makes_its_enrichment_stale(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(engine, jobs[0], [{"kind": "identifier", "subject": "Sheet", "value": "C-301"}])
    query = FactsRequest.build(project_id=project_id, query="C-301")
    assert len(_call(engine, "facts", query)["facts"]) >= 1
    record = _record_of(_records(engine, project_id), jobs[0])
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE knowledge.project_document_mirror_observations SET state = 'seen' "
                "WHERE drive_id = :drive AND path = :path"
            ),
            {"drive": record["drive_id"], "path": record["path"]},
        )
    again = [
        r
        for r in _records(engine, project_id)
        if (r["drive_id"], r["path"]) == (record["drive_id"], record["path"])
    ]
    assert again[0]["enrichment"]["status"] == "stale"
    assert again[0]["enrichment"]["summary"] is None
    assert again[0]["enrichment"]["facts"] == []
    still = [
        item
        for item in _call(engine, "facts", query)["facts"]
        if (item["file"]["drive_id"], item["file"]["path"]) == (record["drive_id"], record["path"])
    ]
    assert still == []


# --- the facts read --------------------------------------------------------------------


def test_the_facts_read_filters_ranks_and_pages(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(
        engine,
        jobs[0],
        [
            {"kind": "identifier", "subject": "Sheet", "value": "A-101"},
            {
                "kind": "date",
                "subject": "Issue date",
                "value": "2026-12-01",
                "date": date(2026, 12, 1),
            },
            {"kind": "other", "subject": "Note", "value": "see A-101 detail 4"},
            {"kind": "amount", "subject": "Contract sum", "value": "$1,250,000"},
        ],
    )
    _plant(
        engine,
        jobs[1],
        [
            {
                "kind": "date",
                "subject": "Bid date",
                "value": "2027-01-15",
                "date": date(2027, 1, 15),
            },
            {"kind": "identifier", "subject": "Sheet", "value": "A-102"},
        ],
    )
    # Paging serves every (file, fact) once. The synthetic world may hold two
    # copies of one document (same SHA-256, two paths): each copy is its own
    # file and serves the content's facts with its own citation.
    everything: list[tuple[str, str, str]] = []
    cursor: str | None = None
    while True:
        page = _call(
            engine, "facts", FactsRequest.build(project_id=project_id, limit=2, cursor=cursor)
        )
        assert len(page["facts"]) <= 2
        everything.extend(
            (item["file"]["drive_id"], item["file"]["path"], item["fact_id"])
            for item in page["facts"]
        )
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(everything) == len(set(everything)) >= 6
    assert len({fact_id for _drive, _path, fact_id in everything}) == 6
    found = _call(engine, "facts", FactsRequest.build(project_id=project_id, query="A-101"))
    values = [item["value"] for item in found["facts"]]
    assert list(dict.fromkeys(values)) == ["A-101", "see A-101 detail 4"]
    item = found["facts"][0]
    assert item["file"]["sha256"] == jobs[0]["sha256"]
    assert item["enrichment"]["currentness"] == "current"
    assert item["citations"][0]["quote"] == "Sheet: A-101"
    dated = _call(
        engine,
        "facts",
        FactsRequest.build(project_id=project_id, kind="date", date_from="2027-01-01"),
    )
    assert {item["value"] for item in dated["facts"]} == {"2027-01-15"}
    identifiers = _call(
        engine, "facts", FactsRequest.build(project_id=project_id, kind="identifier")
    )
    assert {item["value"] for item in identifiers["facts"]} == {"A-101", "A-102"}
    first = _call(engine, "facts", FactsRequest.build(project_id=project_id, limit=2))
    # A claim and its release (lease churn) leave the content, and the cursor, valid.
    key = tuple(jobs[1][name] for name in _KEY[1:])
    clock = eworld.x.world.clock
    with engine.begin() as connection:
        store = SqlProjectDocumentEnrichmentStore(connection)
        later = clock() + timedelta(minutes=5)
        assert store.claim(PRINCIPAL, [key], lease_until=later + timedelta(hours=1), now=later)
        assert store.release(PRINCIPAL, [key], later + timedelta(minutes=1)) == 1
    after = next(j for j in _jobs(engine) if all(j[n] == jobs[1][n] for n in _KEY))
    assert after["updated_at"] > jobs[1]["updated_at"]  # the old generation would conflict
    resumed = _call(
        engine,
        "facts",
        FactsRequest.build(project_id=project_id, limit=2, cursor=first["next_cursor"]),
    )
    assert resumed["facts"]
    # A change of served content (a new enrichment generation) refuses an old cursor.
    with engine.begin() as connection:
        connection.execute(
            update(pdi_enrichment_jobs)
            .where(*(pdi_enrichment_jobs.c[name] == jobs[1][name] for name in _KEY))
            .values(content_at=pdi_enrichment_jobs.c.content_at + text("interval '1 minute'"))
        )
    with pytest.raises(ConflictError):
        _call(
            engine,
            "facts",
            FactsRequest.build(project_id=project_id, limit=2, cursor=first["next_cursor"]),
        )


def test_a_number_is_found_whatever_its_thousands_separators(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(
        engine,
        jobs[0],
        [
            {"kind": "amount", "subject": "Contract sum", "value": "$1,250,000"},
            {"kind": "amount", "subject": "Allowance", "value": "1250000"},
            {"kind": "amount", "subject": "Bond", "value": "$12,500"},
        ],
    )
    for query in ("1250000", "1,250,000", "$1,250,000"):
        found = _call(engine, "facts", FactsRequest.build(project_id=project_id, query=query))
        values = list(dict.fromkeys(item["value"] for item in found["facts"]))
        assert sorted(values) == ["$1,250,000", "1250000"], query
        # Both print the query's number exactly: an exact value ranks first either way.
        assert found["facts"][0]["value"] in {"$1,250,000", "1250000"}


def test_a_failed_job_serves_no_content(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(engine, jobs[0], [{"kind": "identifier", "subject": "Sheet", "value": "F-404"}])
    query = FactsRequest.build(project_id=project_id, query="F-404")
    assert _call(engine, "facts", query)["facts"]
    with engine.begin() as connection:
        connection.execute(
            update(pdi_enrichment_jobs)
            .where(*(pdi_enrichment_jobs.c[name] == jobs[0][name] for name in _KEY))
            .values(status="failed", reason="retries_exhausted", complete=False)
        )
    assert _call(engine, "facts", query)["facts"] == []
    record = _record_of(_records(engine, project_id), jobs[0])
    block = record["enrichment"]
    assert block["status"] == "failed"
    assert block["summary"] is None and block["facts"] == [] and block["topics"] == []
    document = _call(
        engine,
        "document",
        DocumentRequest.build(
            project_id=project_id, drive_id=record["drive_id"], path=record["path"]
        ),
    )
    served = document["enrichment"]
    assert (served["status"], served["currentness"]) == ("failed", "current")
    assert served["summary"] is None and served["facts"] == [] and served["sections"] == []


def test_another_principal_sees_nothing_and_counts_nothing(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(engine, jobs[0], [{"kind": "identifier", "subject": "Sheet", "value": "A-101"}])
    record = _record_of(_records(engine, project_id), jobs[0])
    for read, request in (
        ("facts", FactsRequest.build(project_id=project_id)),
        (
            "document",
            DocumentRequest.build(
                project_id=project_id, drive_id=record["drive_id"], path=record["path"]
            ),
        ),
        ("register", RegisterRequest.build(project_id=project_id)),
        ("corpus_search", CorpusSearchRequest.build(project_id=project_id, query="A-101")),
    ):
        with pytest.raises(NotFoundError):
            _call(engine, read, request, principal=OTHER)


# --- the corpus search and the document read --------------------------------------------


def test_a_corpus_hit_carries_its_document_and_matching_facts(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    # A word the staged text of one enriched document starts with (the synthetic
    # world's documents vary, so the first job that has one is used).
    word, job = None, jobs[0]
    with engine.connect() as connection:
        for job in jobs:
            if job["status"] != "enriched":
                continue
            word = connection.execute(
                text(
                    "SELECT split_part(trim(text), ' ', 1) FROM "
                    "knowledge.project_document_extraction_passages WHERE sha256 = :sha "
                    "AND extractor_id = :ex AND split_part(trim(text), ' ', 1) ~ '^[A-Za-z]{4,}$' "
                    "ORDER BY ordinal LIMIT 1"
                ),
                {"sha": job["sha256"], "ex": job["extractor_id"]},
            ).scalar_one_or_none()
            if word is not None:
                break
    assert word is not None, "no enriched synthetic document starts with a word"
    _plant(
        engine,
        job,
        [
            {"kind": "other", "subject": f"{word} reference", "value": "R-7"},
            {"kind": "other", "subject": "Unrelated", "value": "Z-9"},
        ],
    )
    found = _call(
        engine, "corpus_search", CorpusSearchRequest.build(project_id=project_id, query=word)
    )
    ours = [hit for hit in found["hits"] if hit["sha256"] == job["sha256"]]
    assert ours, word
    hit = ours[0]
    assert hit["document"]["enrichment_status"] == "enriched"
    assert hit["document"]["summary"] == job["summary_text"]
    assert [fact["value"] for fact in hit["facts"]] == ["R-7"]
    lean = _call(
        engine,
        "corpus_search",
        CorpusSearchRequest.build(project_id=project_id, query=word, include_enrichment=False),
    )
    assert all("document" not in item and "facts" not in item for item in lean["hits"])


def test_the_document_read_serves_everything_and_pages_facts(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    planted = [{"kind": "other", "subject": f"Item {n}", "value": f"V{n}"} for n in range(1, 206)]
    planted[0] = {**planted[0], "group": "1" * 32}
    planted[1] = {**planted[1], "group": "1" * 32}
    _plant(engine, jobs[0], planted)
    record = _record_of(_records(engine, project_id), jobs[0])
    request = DocumentRequest.build(
        project_id=project_id, drive_id=record["drive_id"], path=record["path"]
    )
    first = _call(engine, "document", request)
    enrichment = first["enrichment"]
    assert enrichment["currentness"] == "current" and enrichment["status"] == "enriched"
    assert enrichment["fact_count"] == 205 and len(enrichment["facts"]) == 200
    assert enrichment["conflicts"] == [
        {
            "conflict_group": "1" * 32,
            "fact_ids": [enrichment["facts"][0]["fact_id"], enrichment["facts"][1]["fact_id"]],
        }
    ]
    assert enrichment["summary"] == jobs[0]["summary_text"]
    assert enrichment["summary_citations"] and enrichment["summary_citations"][0]["citation"]
    assert enrichment["gaps"]["unread_chunks"] == 0
    assert first["file"]["path"] == record["path"]
    if jobs[0]["tier"] == "hierarchical":
        assert enrichment["sections"] and enrichment["sections"][0]["citations"]
    second = _call(
        engine,
        "document",
        DocumentRequest.build(
            project_id=project_id,
            drive_id=record["drive_id"],
            path=record["path"],
            cursor=first["next_cursor"],
        ),
    )
    assert [f["value"] for f in second["enrichment"]["facts"]] == [f"V{n}" for n in range(201, 206)]
    assert second["next_cursor"] is None
    with pytest.raises(NotFoundError):
        _call(
            engine,
            "document",
            DocumentRequest.build(project_id=project_id, drive_id=record["drive_id"], path="no"),
        )


# --- the revision ----------------------------------------------------------------------


_CHECK: Final = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE conname = 'capability_is_known' AND conrelid = 'knowledge.audit_events'::regclass"
)


def _check(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text(_CHECK)).scalar_one())


@pytest.mark.migration_edge
def test_the_revision_admits_the_two_names_and_refuses_a_downgrade_with_history(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), REVISION)
    assert all(name in _check(empty_engine) for name in NAMES)
    for name in sorted(NAMES):
        _audit(empty_engine, capability=name, purpose="project_documents_read")
    _audit(empty_engine, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade 3f2f8e7a54d9"):
        command.downgrade(_config(), PARENT)
    assert all(name in _check(empty_engine) for name in NAMES)
    with empty_engine.begin() as connection:
        connection.execute(
            text("DELETE FROM knowledge.audit_events WHERE capability = ANY(:names)"),
            {"names": sorted(NAMES)},
        )
    command.downgrade(_config(), PARENT)
    definition = _check(empty_engine)
    assert not any(name in definition for name in NAMES)
    assert "project_documents.corpus_search" in definition
    assert "files.publication.monitor" in definition
    with pytest.raises(DBAPIError):
        _audit(empty_engine, capability="project_documents.facts", purpose="project_documents_read")


# --- EIX-1b: the serving gates in SQL ----------------------------------------------------


def test_the_repository_filters_fact_kinds_and_families_in_sql(eworld: EWorld) -> None:
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(
        engine,
        jobs[0],
        [
            {"kind": "identifier", "subject": "Sheet", "value": "A-101"},
            {"kind": "amount", "subject": "Contract sum", "value": "$1,250,000"},
            {"kind": "quantity", "subject": "Copies", "value": "3", "group": "1" * 32},
            {"kind": "amount", "subject": "Copies", "value": "4", "group": "1" * 32},
        ],
    )
    key = (jobs[0]["sha256"], jobs[0]["extractor_id"], jobs[0]["extractor_version"])
    kinds = ["identifier", "quantity"]
    with engine.connect() as connection:
        sql = SqlProjectDocumentRegister(connection)
        top = sql.top_facts(PRINCIPAL, project_id, [key], 10, kinds=kinds)
        assert sorted(f.kind for f in top[key]) == ["identifier", "quantity"]
        assert len(sql.top_facts(PRINCIPAL, project_id, [key], 10)[key]) == 4
        mentioning = sql.facts_mentioning(PRINCIPAL, project_id, [key], ["copies"], 10, kinds=kinds)
        assert [f.kind for f in mentioning[key]] == ["quantity"]
        page = sql.document_facts(PRINCIPAL, project_id, key, after=None, limit=10, kinds=kinds)
        assert sorted(f.kind for f in page) == ["identifier", "quantity"]
        conflicting = sql.conflicting_facts(PRINCIPAL, project_id, key, kinds=kinds)
        assert [f.kind for f in conflicting] == ["quantity"]
        candidates: dict[str, Any] = {
            "drive_id": None,
            "path_prefix": None,
            "kind": None,
            "date_from": None,
            "date_to": None,
            "required": [],
            "limit": 100,
        }
        found = sql.fact_candidates(PRINCIPAL, project_id, kinds=kinds, **candidates)
        assert found and {c.fact.kind for c in found} <= set(kinds)
        other = [e for e in ("pdf", "text") if e != key[1]]
        none = sql.fact_candidates(PRINCIPAL, project_id, extractor_ids=other, **candidates)
        assert all(c.extractor_id != key[1] for c in none)


def test_closed_gates_serve_every_current_fact_as_evidence_end_to_end(eworld: EWorld) -> None:
    """EIX-1c: with nothing qualified, a current file still serves its facts as
    evidence items (quote, locator, citation, kind) and withholds the summary as
    an unverified reading; nothing is `withheld` as a whole any more."""
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(engine, jobs[0], [{"kind": "identifier", "subject": "Sheet", "value": "A-101"}])
    closed = ServingPolicy.parse("", "", "")
    records = _records(engine, project_id, serving=closed)
    assert not [r for r in records if r["enrichment"]["status"] == "withheld"]
    block = _record_of(records, jobs[0])["enrichment"]
    assert block["status"] == "enriched" and block["facts"] == []
    assert block["withheld"] == ["summary"] and block["reason"] == "unverified_reading"
    assert block["summary"] is None and block["topics"] == []
    assert [e["quote"] for e in block["evidence"]] == ["Sheet: A-101"]
    assert set(block["evidence"][0]) == {
        "fact_id",
        "kind",
        "quote",
        "locator",
        "citation",
        "citation_tag",
        "citations",
    }
    facts = _call(engine, "facts", FactsRequest.build(project_id=project_id), serving=closed)
    assert facts["facts"] == [] and {e["quote"] for e in facts["evidence"]} == {"Sheet: A-101"}
    assert facts["trust"] == TRUST


def test_the_default_policy_structures_identifiers_and_dates_end_to_end(eworld: EWorld) -> None:
    """EIX-1c defaults through SQL: identifiers and dates structured and labelled,
    every other kind an evidence item; model readings only on request; the trust
    note once per response; stale serves nothing."""
    engine, project_id, jobs = _enriched_world(eworld)
    _plant(
        engine,
        jobs[0],
        [
            {"kind": "identifier", "subject": "Sheet", "value": "A-101"},
            {"kind": "amount", "subject": "Contract sum", "value": "$1,250,000"},
            {"kind": "date", "subject": "Bid", "value": "2027-01-15", "date": date(2027, 1, 15)},
            {"kind": "quantity", "subject": "Copies", "value": "3", "group": "1" * 32},
            {"kind": "quantity", "subject": "Copies", "value": "4", "group": "1" * 32},
        ],
    )
    defaults = ServingPolicy.parse()
    labels = {"reading": "model", "verified": False, "reading_status": "unverified"}
    record = _record_of(_records(engine, project_id, serving=defaults), jobs[0])
    block = record["enrichment"]
    assert [f["value"] for f in block["facts"]] == ["A-101", "2027-01-15"]
    assert all({k: f[k] for k in labels} == labels for f in block["facts"])
    assert [e["quote"] for e in block["evidence"]] == [
        "Contract sum: $1,250,000",
        "Copies: 3",
        "Copies: 4",
    ]
    assert all("value" not in e and "subject" not in e for e in block["evidence"])
    assert block["summary"] is None and block["reason"] == "unverified_reading"
    page = _call(
        engine,
        "register",
        RegisterRequest.build(project_id=project_id, limit=50),
        serving=defaults,
    )
    assert page["trust"] == TRUST and json.dumps(page).count(TRUST) == 1
    # Search: an amount's quote still finds it, as evidence.
    found = _call(
        engine,
        "facts",
        FactsRequest.build(project_id=project_id, query="1250000"),
        serving=defaults,
    )
    assert found["facts"] == []
    assert [e["quote"] for e in found["evidence"]][:1] == ["Contract sum: $1,250,000"]
    request = DocumentRequest.build(
        project_id=project_id, drive_id=record["drive_id"], path=record["path"]
    )
    document = _call(engine, "document", request, serving=defaults)
    enrichment = document["enrichment"]
    assert [f["value"] for f in enrichment["facts"]] == ["A-101", "2027-01-15"]
    assert len(enrichment["evidence"]) == 3 and enrichment["conflicts"] == []
    assert enrichment["summary"] is None and enrichment["sections"] == []
    assert document["trust"] == TRUST
    asked = _call(
        engine,
        "document",
        DocumentRequest.build(
            project_id=project_id,
            drive_id=record["drive_id"],
            path=record["path"],
            include_model_reading=True,
        ),
        serving=defaults,
    )["enrichment"]
    assert asked["summary"] == jobs[0]["summary_text"] and asked["summary_reading"] == labels
    assert [e["value"] for e in asked["evidence"]] == ["$1,250,000", "3", "4"]
    assert [(g["conflict_group"], len(g["fact_ids"])) for g in asked["conflicts"]] == [
        ("1" * 32, 2)
    ]
    with engine.begin() as connection:
        connection.execute(
            update(pdi_enrichment_jobs)
            .where(*(pdi_enrichment_jobs.c[name] == jobs[0][name] for name in _KEY))
            .values(input_marker="content:999")
        )
    stale = _record_of(_records(engine, project_id, serving=defaults), jobs[0])["enrichment"]
    assert stale["status"] == "stale" and stale["facts"] == [] and stale["evidence"] == []
