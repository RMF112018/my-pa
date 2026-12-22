"""WP-NIX-2: My PA's own register and corpus search against a live server.

The `database` tier, on a disposable head-migrated clone. Two synthetic worlds:

* the WP-PDI-10/11 SharePoint world (`cworld`): real mirror, extraction and
  classification passes over synthetic library copies, then the register and
  corpus search read what those passes recorded;
* the WP-NIX-1 native world (`world`): a project with **no** PDI registration,
  a synthetic NAS corpus folder registered as a native root, extracted by the
  real extraction pass, then searched.

Then the revision (`9d4e1b6a2c70`): the admitted capability names, the stored
vector and its index, and the refusing downgrade. Every name, id, path and
byte is SYNTHETIC.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

import pytest
from alembic import command
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.exc import DBAPIError

from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError
from my_pa.application.project_document_register import (
    CorpusSearchRequest,
    ProjectDocumentRegisterReads,
    RegisterRequest,
)
from my_pa.domain.project_documents.register import CONTENT_METHODS, EnrichmentMethod
from my_pa.infrastructure.persistence.project_document_register import (
    SqlProjectDocumentRegister,
)
from my_pa.infrastructure.persistence.tables import (
    project_document_extraction_passages,
    project_document_mirror_observations,
    project_document_mirror_roots,
)
from tests.database.test_phase_b_audit_vocabulary_migration import (
    SETTLED_CAPABILITY,
    SETTLED_PURPOSE,
    _audit,
)
from tests.database.test_project_document_classification import CWorld
from tests.database.test_project_document_classification import cworld as cworld
from tests.database.test_project_document_extraction import XWorld
from tests.database.test_project_document_extraction import xworld as xworld
from tests.database.test_project_document_native_roots import World, _config
from tests.database.test_project_document_native_roots import empty_engine as empty_engine
from tests.database.test_project_document_native_roots import world as world
from tests.database.test_project_documents import OTHER, PRINCIPAL

pytestmark = pytest.mark.database

NATIVE_TEXT: Final = "Pour log: the slump test passed at four inches for the deck."


def _register(engine: Engine, request: RegisterRequest, principal: str = PRINCIPAL) -> Any:  # noqa: ANN401
    with engine.connect() as connection:
        reads = ProjectDocumentRegisterReads(
            SqlProjectDocumentRegister(connection), principal_id=principal
        )
        return reads.register(request)


def _search(engine: Engine, request: CorpusSearchRequest, principal: str = PRINCIPAL) -> Any:  # noqa: ANN401
    with engine.connect() as connection:
        reads = ProjectDocumentRegisterReads(
            SqlProjectDocumentRegister(connection), principal_id=principal
        )
        return reads.corpus_search(request)


def _all_records(engine: Engine, project_id: str, **filters: object) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        page = _register(
            engine,
            RegisterRequest.build(project_id=project_id, limit=2, cursor=cursor, **filters),
        )
        records.extend(page["records"])
        cursor = page["next_cursor"]
        if cursor is None:
            return records


def _observed(engine: Engine, project_id: str) -> int:
    o, r = project_document_mirror_observations, project_document_mirror_roots
    with engine.connect() as connection:
        return int(
            connection.execute(
                select(func.count())
                .select_from(
                    o.join(r, (r.c.drive_id == o.c.drive_id) & (r.c.project_id == o.c.project_id))
                )
                .where(o.c.project_id == project_id, r.c.enabled.is_(True))
            ).scalar_one()
        )


# --- the register over a SharePoint library world --------------------------------------


def test_the_register_lists_every_observed_file_once_with_one_closed_method(
    cworld: CWorld,
) -> None:
    cworld.run()
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    records = _all_records(engine, project_id)
    assert len(records) == _observed(engine, project_id) > 0
    keys = [(r["drive_id"], r["path"]) for r in records]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    methods = {r["enrichment_method"] for r in records}
    assert methods <= {m.value for m in EnrichmentMethod}
    # Rules only: content is covered by rules, never by the model.
    assert EnrichmentMethod.CONTENT_RULES.value in methods
    assert EnrichmentMethod.CONTENT_MODEL.value not in methods
    for record in records:
        covered = record["enrichment_method"] in {m.value for m in CONTENT_METHODS}
        assert record["content_covered"] is covered
        if covered:
            assert record["extraction"]["status"] in ("staged", "partial")
            assert record["classification"]["status"] == "content_classified"


def test_the_first_page_counts_every_method_per_root_and_later_pages_do_not(
    cworld: CWorld,
) -> None:
    cworld.run()
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    first = _register(engine, RegisterRequest.build(project_id=project_id, limit=1))
    roots = first["roots"]
    assert roots and all(root["root_kind"] == "sharepoint" for root in roots)
    records = _all_records(engine, project_id)
    by_root: dict[str, dict[str, int]] = {}
    for record in records:
        tally = by_root.setdefault(record["drive_id"], {})
        tally[record["enrichment_method"]] = tally.get(record["enrichment_method"], 0) + 1
    for root in roots:
        methods = root["methods"]
        expected = by_root.get(root["drive_id"], {})
        assert {
            k: v for k, v in methods.items() if k not in ("total", "content_covered") and v
        } == expected
        assert methods["total"] == sum(expected.values())
    second = _register(
        engine, RegisterRequest.build(project_id=project_id, limit=1, cursor=first["next_cursor"])
    )
    assert second["roots"] is None


def test_the_model_stage_is_recorded_as_content_model_with_an_advisory_summary(
    cworld: CWorld,
) -> None:
    cworld.run()
    cworld.run(model=True)
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    records = _all_records(engine, project_id)
    modelled = [r for r in records if r["enrichment_method"] == "content_model"]
    assert modelled
    for record in modelled:
        assert record["classification"]["model_state"] == "done"
        if record["classification"]["summary"] is not None:
            assert record["classification"]["summary_label"] == "advisory_model_summary"


def test_a_cursor_is_bound_to_its_request(cworld: CWorld) -> None:
    cworld.run()
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    first = _register(engine, RegisterRequest.build(project_id=project_id, limit=1))
    assert first["next_cursor"]
    with pytest.raises(ConflictError):
        _register(
            engine,
            RegisterRequest.build(
                project_id=project_id, limit=1, path_prefix="x", cursor=first["next_cursor"]
            ),
        )
    with pytest.raises(InvalidRequestError):
        _register(engine, RegisterRequest.build(project_id=project_id, cursor="not-a-cursor"))


def test_an_unowned_or_foreign_project_is_not_found(cworld: CWorld) -> None:
    cworld.run()
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    with pytest.raises(NotFoundError):
        _register(engine, RegisterRequest.build(project_id=project_id), principal=OTHER)
    with pytest.raises(NotFoundError):
        _search(
            engine, CorpusSearchRequest.build(project_id=project_id, query="pile"), principal=OTHER
        )
    with pytest.raises(NotFoundError):
        _register(engine, RegisterRequest.build(project_id="prj_" + "0" * 26))


def test_a_disabled_root_leaves_the_register_and_the_search(cworld: CWorld) -> None:
    cworld.run()
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    word = _a_staged_word(engine)
    assert _search(engine, CorpusSearchRequest.build(project_id=project_id, query=word))["hits"]
    with engine.begin() as connection:
        connection.execute(
            update(project_document_mirror_roots)
            .where(project_document_mirror_roots.c.project_id == project_id)
            .values(enabled=False)
        )
    assert _all_records(engine, project_id) == []
    assert (
        _search(engine, CorpusSearchRequest.build(project_id=project_id, query=word))["hits"] == []
    )


def test_the_corpus_search_finds_staged_text_of_current_files_and_pages(cworld: CWorld) -> None:
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    word = _a_staged_word(engine)
    page = _search(engine, CorpusSearchRequest.build(project_id=project_id, query=word, limit=1))
    hit = page["hits"][0]
    assert hit["evidence_label"] == "source_passage_as_captured"
    assert word.lower() in hit["excerpt"].lower()
    assert hit["root_kind"] == "sharepoint"
    if page["next_cursor"]:
        following = _search(
            engine,
            CorpusSearchRequest.build(
                project_id=project_id, query=word, limit=1, cursor=page["next_cursor"]
            ),
        )
        assert following["hits"] and following["hits"][0] != hit
    none = _search(engine, CorpusSearchRequest.build(project_id=project_id, query="zyzzogeton"))
    assert none["hits"] == [] and none["next_cursor"] is None


def _a_staged_word(engine: Engine) -> str:
    with engine.connect() as connection:
        texts = connection.execute(select(project_document_extraction_passages.c.text)).scalars()
        for value in texts:
            for word in value.split():
                cleaned = "".join(ch for ch in word if ch.isalpha())
                if len(cleaned) >= 6:
                    return cleaned
    raise AssertionError("no staged passage text")


# --- the native corpus: no registration, no INDEX --------------------------------------


def test_a_native_corpus_is_registered_extracted_and_searchable_without_a_registration(
    world: World, tmp_path: Path
) -> None:
    corpus = world.root / "Synth Knowledge" / "Logs"
    corpus.mkdir(parents=True)
    (corpus / "pour.txt").write_text(NATIVE_TEXT)
    drive = world.register()
    world.run()
    extraction = XWorld(world, tmp_path / "scratch")  # type: ignore[arg-type]
    extraction.run()
    records = {r["path"]: r for r in _all_records(world.engine, world.project_id)}
    pour = records["Synth Knowledge/Logs/pour.txt"]
    assert pour["root_kind"] == "native" and pour["drive_id"] == drive
    assert pour["extraction"]["status"] == "staged"
    assert pour["enrichment_method"] == "pending"  # not yet classified
    page = _search(
        world.engine, CorpusSearchRequest.build(project_id=world.project_id, query="slump test")
    )
    assert [hit["path"] for hit in page["hits"]] == ["Synth Knowledge/Logs/pour.txt"]
    assert page["hits"][0]["root_kind"] == "native"
    scoped = _search(
        world.engine,
        CorpusSearchRequest.build(
            project_id=world.project_id, query="slump", path_prefix="Synth Knowledge/Manuals/"
        ),
    )
    assert scoped["hits"] == []


def test_a_changed_native_file_is_never_matched_by_its_old_text(
    world: World, tmp_path: Path
) -> None:
    corpus = world.root / "Synth Knowledge" / "Logs"
    corpus.mkdir(parents=True)
    (corpus / "pour.txt").write_text(NATIVE_TEXT)
    world.register()
    world.run()
    extraction = XWorld(world, tmp_path / "scratch")  # type: ignore[arg-type]
    extraction.run()
    (corpus / "pour.txt").write_text("Pour log replaced: cylinder breaks only.")
    world.run()
    world.run()
    query = CorpusSearchRequest.build(project_id=world.project_id, query="slump")
    assert _search(world.engine, query)["hits"] == []


# --- the revision ------------------------------------------------------------------------


def _scalar(engine: Engine, statement: str) -> Any:  # noqa: ANN401
    with engine.connect() as connection:
        return connection.execute(text(statement)).scalar_one()


_CHECK: Final = (
    "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'capability_is_known'"
)
_VECTOR: Final = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_name = 'project_document_extraction_passages' AND column_name = 'search_vector'"
)


@pytest.mark.migration_edge
def test_the_revision_admits_both_reads_stores_the_vector_and_restores_on_downgrade(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), "9d4e1b6a2c70")
    definition = _scalar(empty_engine, _CHECK)
    assert "project_documents.register" in definition
    assert "project_documents.corpus_search" in definition
    index = _scalar(
        empty_engine,
        "SELECT indexdef FROM pg_indexes "
        "WHERE indexname = 'project_document_extraction_passages_search_vector'",
    )
    assert "gin (search_vector)" in index
    assert _scalar(empty_engine, _VECTOR) == 1
    command.downgrade(_config(), "7c1698fa0d84")
    assert "project_documents.register" not in _scalar(empty_engine, _CHECK)
    assert "records.cite" in _scalar(empty_engine, _CHECK)
    assert _scalar(empty_engine, _VECTOR) == 0


@pytest.mark.migration_edge
def test_both_reads_are_audited_and_the_downgrade_refuses_while_one_is(
    empty_engine: Engine,
) -> None:
    command.upgrade(_config(), "9d4e1b6a2c70")
    for name in ("project_documents.register", "project_documents.corpus_search"):
        _audit(empty_engine, capability=name, purpose="project_documents_read")
    _audit(empty_engine, capability=SETTLED_CAPABILITY, purpose=SETTLED_PURPOSE)
    with pytest.raises(DBAPIError, match="refusing to downgrade 9d4e1b6a2c70"):
        command.downgrade(_config(), "7c1698fa0d84")
    assert _scalar(empty_engine, _VECTOR) == 1
    assert "project_documents.register" in _scalar(empty_engine, _CHECK)
