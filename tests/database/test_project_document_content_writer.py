"""WP-PDI-12: the native CONTENT writer against PostgreSQL and a synthetic workspace.

The WP-PDI-11 world (`cworld`: an admitted INDEX, verified mirror bindings,
staged WP-PDI-10 extraction and native classification) with CONTENT enabled and
the writer claim taken. Each test drives real passes of the writer, which
writes PDI-PUB CONTENT under the synthetic `mcp` workspace's project root and
admits it through the unchanged WP-PDI-2 rules. Faults are injected by
wrapping that workspace's store. Synthetic only.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError

from my_pa.application.project_document_content_writer import (
    TAIL_FILES,
    ContentWriterLockedError,
    ContentWriterSettings,
    ProjectDocumentContentWriter,
)
from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    PassageSemantics,
    ProjectDocumentReads,
)
from my_pa.application.project_documents import (
    AdmissionSettings,
    ProjectDocumentAdmission,
    RegistrationRefusedError,
)
from my_pa.bootstrap.project_document_content_writer import (
    PDI_CONTENT_WRITER_LOCK_KEY,
    content_writer_sessions,
)
from my_pa.bootstrap.project_documents import project_document_sessions
from my_pa.contracts.ports import FileWorkspaceStore
from my_pa.domain.project_documents import contract
from my_pa.domain.project_documents.content import ContentLimits
from my_pa.domain.project_documents.content_writer import PRODUCER_NAME
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.file_workspace import workspace_lock_key
from my_pa.infrastructure.persistence.project_document_content_writer import (
    SqlProjectDocumentContentWriterStore,
)
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    file_workspace_versions,
    project_document_admissions,
    project_document_classification_jobs,
    project_document_content_objects,
    project_document_content_states,
    project_document_content_writer_generations,
    project_document_content_writer_items,
    project_document_content_writer_states,
    project_document_current,
    project_document_extraction_jobs,
    project_document_extraction_passages,
    project_document_heads,
    project_document_kind_states,
    project_document_mirror_bindings,
    project_document_mirror_observations,
)
from tests.database.test_project_document_classification import CWorld
from tests.database.test_project_document_classification import cworld as cworld
from tests.database.test_project_document_extraction import TEAM_ITEMS as EXTRACTION_TEAM_ITEMS
from tests.database.test_project_document_extraction import xworld as xworld
from tests.database.test_project_document_semantic import MODEL as SEMANTIC_MODEL
from tests.database.test_project_document_semantic import (
    ConceptModel,
    concept_vector,
    semantic_index,
)
from tests.database.test_project_documents import PRINCIPAL
from tests.pdi_publication_samples import SYNTHETIC_ROOT

pytestmark = pytest.mark.database

POINTER = f"{SYNTHETIC_ROOT}/CONTENT/manifest.json"


class FaultyStore:
    """Delegates to the real store; records published paths and runs hooks by path."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self.inner = inner
        self.published: list[str] = []
        #: path suffix -> a hook run just before that path is published
        self.before_publish: dict[str, Callable[[str], None]] = {}
        #: path suffix -> bytes a download of that path returns instead
        self.tamper: dict[str, bytes] = {}

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self.inner, name)

    def publish_upload(self, upload_id: str, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        for suffix, hook in list(self.before_publish.items()):
            if path.endswith(suffix):
                del self.before_publish[suffix]
                hook(path)
        result = self.inner.publish_upload(upload_id, path, **kwargs)
        self.published.append(path)
        return result

    def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        for suffix, data in self.tamper.items():
            if path.endswith(suffix):
                return _Reader(data)
        return self.inner.open_download(path, **kwargs)


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def read_range(self, start: int, size: int) -> Iterator[bytes]:
        yield self.data[start : start + size]

    def close(self) -> None:
        return None


@dataclass
class WWorld:
    c: CWorld
    store: FaultyStore = field(init=False)
    mode: str = "direct"

    def __post_init__(self) -> None:
        self.store = FaultyStore(self.c.x.world.mcp_store)

    @property
    def engine(self) -> Engine:
        return self.c.engine

    @property
    def project_id(self) -> str:
        return self.c.x.world.project_id

    @property
    def root(self) -> Path:
        return self.c.x.world.project.root

    def stores(self, workspace_id: str) -> FileWorkspaceStore:
        if workspace_id == "mcp":
            return self.store  # type: ignore[return-value]
        return self.c.x.world.stores(workspace_id)

    #: The admission's settings (a test narrows its chain budget here).
    admission_settings: AdmissionSettings = field(
        default_factory=lambda: AdmissionSettings(retry_base_seconds=900)
    )

    def admission(self) -> ProjectDocumentAdmission:
        return ProjectDocumentAdmission(
            stores=self.stores,
            sessions=content_writer_sessions(self.engine),
            settings=self.admission_settings,
            clock=self.c.x.world.clock,
        )

    def writer(self, **overrides: Any) -> ProjectDocumentContentWriter:  # noqa: ANN401
        return ProjectDocumentContentWriter(
            sessions=content_writer_sessions(self.engine),
            stores=self.stores,
            admission=self.admission(),
            write_mode=lambda ws: self.mode if ws == "mcp" else "read_only",
            settings=ContentWriterSettings(**overrides),
            clock=self.c.x.world.clock,
            lock=lambda: single_flight(self.engine, key=PDI_CONTENT_WRITER_LOCK_KEY),
        )

    def run(self, *, dry_run: bool = False, **overrides: Any) -> dict[str, int]:  # noqa: ANN401
        self.c.x.world.clock.tick()
        writer = self.writer(**overrides)
        return dict(writer.run(PRINCIPAL, dry_run=dry_run, project_id=self.project_id).counts)

    def head(self) -> str | None:
        table = project_document_heads
        with self.engine.connect() as connection:
            return connection.execute(
                select(table.c.active_publication_id).where(
                    table.c.kind == PublicationKind.CONTENT.value
                )
            ).scalar_one_or_none()

    def pointer(self) -> dict[str, Any] | None:
        path = self.root / "CONTENT" / "manifest.json"
        return json.loads(path.read_bytes()) if path.exists() else None

    def count(self, table: Any, *where: Any) -> int:  # noqa: ANN401
        with self.engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count()).select_from(table).where(*where)
                ).scalar_one()
            )

    def generations(self) -> dict[str, str]:
        table = project_document_content_writer_generations
        with self.engine.connect() as connection:
            rows = connection.execute(select(table.c.publication_id, table.c.state)).all()
        return {row.publication_id: row.state for row in rows}

    def valid(self) -> dict[str, tuple[str, str]]:
        """`version_key -> (item, status)` of every stored object."""
        objects, states = project_document_content_objects, project_document_content_states
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(objects.c.version_key, objects.c.item_id, states.c.status).join(
                    states, states.c.version_key == objects.c.version_key
                )
            ).all()
        return {row.version_key: (row.item_id, row.status) for row in rows}

    def items(self) -> list[str]:
        """The item ids of the objects the writer built."""
        table = project_document_content_writer_items
        with self.engine.connect() as connection:
            return sorted(
                connection.execute(
                    select(table.c.item_id).where(table.c.status == "built")
                ).scalars()
            )

    def set_binding(self, item_id: str, status: str) -> None:
        table = project_document_mirror_bindings
        with self.engine.begin() as connection:
            connection.execute(
                update(table)
                .where(table.c.item_id == item_id)
                .values(status=status, reason="synthetic")
            )

    def snapshot(self) -> list[Any]:
        """Extraction and classification state (a recovery never touches it)."""
        found: list[Any] = []
        with self.engine.connect() as connection:
            for table in (
                project_document_extraction_jobs,
                project_document_extraction_passages,
                project_document_classification_jobs,
            ):
                found.append(sorted(tuple(row) for row in connection.execute(select(table))))
        return found

    def files(self) -> set[str]:
        base = self.root / "CONTENT"
        return {str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()}


@pytest.fixture
def wworld(cworld: CWorld) -> Iterator[WWorld]:
    cworld.run()
    world = cworld.x.world
    world.admission.set_enabled(PRINCIPAL, world.project_id, PublicationKind.CONTENT, enabled=True)
    w = WWorld(cworld)
    w.writer().set_claim(PRINCIPAL, world.project_id, enabled=True)
    yield w


# --- publish and admit -----------------------------------------------------------------


def test_one_pass_publishes_verified_versions_and_admits_them_at_once(wworld: WWorld) -> None:
    counts = wworld.run()
    assert counts["published"] == 1
    head = wworld.head()
    pointer = wworld.pointer()
    assert head is not None and pointer is not None
    assert pointer["publication_id"] == head
    assert pointer["previous_publication_id"] is None
    assert wworld.generations() == {head: "admitted"}
    built = wworld.items()
    assert built and counts["item_built"] == len(built)
    assert {status for _, status in wworld.valid().values()} == {"valid"}
    with wworld.engine.connect() as connection:
        producer = connection.execute(
            select(project_document_admissions.c.producer).where(
                project_document_admissions.c.publication_id == head
            )
        ).scalar_one()
    assert producer["name"] == PRODUCER_NAME
    # The consumer serves the passages as current evidence.
    passages = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
    assert passages
    assert {p.item_id for p in passages} == set(built)


def test_a_second_pass_with_nothing_new_writes_nothing(wworld: WWorld) -> None:
    wworld.run()
    before = (wworld.head(), wworld.files(), wworld.generations())
    counts = wworld.run()
    assert counts == {"idle": 1}
    assert (wworld.head(), wworld.files(), wworld.generations()) == before


def test_budgets_split_the_work_into_a_linear_chain(wworld: WWorld) -> None:
    wworld.run(max_documents=1)
    first = wworld.head()
    assert len(wworld.valid()) == 1
    wworld.run(max_documents=1)
    second = wworld.head()
    assert second != first
    assert wworld.pointer()["previous_publication_id"] == first  # type: ignore[index]
    while wworld.run(max_documents=1).get("published"):
        pass
    assert len(wworld.valid()) == len(wworld.items())
    assert set(wworld.generations().values()) == {"admitted"}


def test_the_envelope_is_published_after_every_object_and_the_pointer_last(
    wworld: WWorld,
) -> None:
    wworld.run()
    published = [p.rsplit("/CONTENT/", 1)[-1] for p in wworld.store.published]
    assert published[-1] == "manifest.json"
    envelope = next(i for i, p in enumerate(published) if p.endswith("/publication.json"))
    assert envelope == len(published) - 2
    assert all(
        i < envelope
        for i, p in enumerate(published)
        if p.startswith("LIBRARIES/") or p.endswith(".jsonl")
    )


def test_a_dry_run_builds_and_validates_but_writes_nothing(wworld: WWorld) -> None:
    writer = wworld.writer()
    report = writer.run(PRINCIPAL, dry_run=True, project_id=wworld.project_id)
    assert report.counts["would_publish"] == 1
    (plan,) = report.plan
    assert str(plan["publication_id"]).startswith("cnt_")
    assert plan["objects"] == report.counts["item_built"]
    assert not (wworld.root / "CONTENT").exists()
    assert wworld.count(project_document_content_writer_items) == 0
    assert wworld.count(project_document_content_writer_generations) == 0
    state = writer.status(PRINCIPAL)["projects"][0]  # type: ignore[index]
    assert state["attempts"] == 0
    # The real pass then publishes exactly the planned generation.
    wworld.run()
    assert wworld.head() == plan["publication_id"]


# --- ownership and conflicts -------------------------------------------------------------


def test_a_pointer_the_writer_did_not_write_is_an_ownership_conflict(wworld: WWorld) -> None:
    (wworld.root / "CONTENT").mkdir(parents=True)
    foreign = "cnt_" + "9" * 64
    registry = contract.registry(wworld.c.x.world.project.registry_bytes)
    from my_pa.domain.project_documents.content_writer import pointer_bytes

    data = pointer_bytes(
        registry,
        foreign,
        b"{}",
        committed=wworld.c.x.world.clock.now,
        source_observed=wworld.c.x.world.clock.now,
        previous=None,
    )
    (wworld.root / "CONTENT" / "manifest.json").write_bytes(data)
    counts = wworld.run()
    assert counts == {"ownership_conflict": 1}
    assert wworld.files() == {"manifest.json"}
    assert wworld.count(project_document_content_writer_items) == 0


def test_a_head_another_producer_admitted_is_an_ownership_conflict(wworld: WWorld) -> None:
    wworld.run()
    with wworld.engine.begin() as connection:
        connection.execute(
            update(project_document_admissions)
            .where(project_document_admissions.c.publication_id == wworld.head())
            .values(producer={"name": "someone-else", "version": "1", "run_reference": None})
        )
    wworld.set_binding(wworld.items()[0], "conflict")
    files = wworld.files()
    assert wworld.run() == {"ownership_conflict": 1}
    assert wworld.files() == files


def test_a_moved_pointer_is_a_cas_conflict_and_the_last_good_head_stays(
    wworld: WWorld,
) -> None:
    wworld.run(max_documents=1)
    good = wworld.head()
    pointer_path = wworld.root / "CONTENT" / "manifest.json"
    original = pointer_path.read_bytes()

    def touch(_: str) -> None:  # same bytes, new version: another writer moved it
        pointer_path.write_bytes(original + b" ")
        pointer_path.write_bytes(original)

    # The pointer moves while the generation is being staged (before the envelope).
    wworld.store.before_publish["/publication.json"] = touch
    counts = wworld.run(max_documents=1)
    assert (counts["item_built"], counts["pointer_conflict"]) == (1, 1)
    assert wworld.head() == good
    assert pointer_path.read_bytes() == original
    staged = [k for k, v in wworld.generations().items() if v == "staged"]
    assert len(staged) == 1
    # The retry (the project's backoff bypassed by --project) reuses the staged
    # output and publishes the very same generation id.
    wworld.run(max_documents=1)
    assert wworld.head() == staged[0]
    assert wworld.generations()[staged[0]] == "admitted"


def test_a_readback_mismatch_is_recorded_as_committed_and_admits_nothing(
    wworld: WWorld,
) -> None:
    wworld.store.tamper["CONTENT/manifest.json"] = b"{}"
    counts = wworld.run()
    assert counts.get("readback_mismatch") == 1
    assert wworld.head() is None
    # The pointer is not restored (its bytes may be another writer's): the
    # generation is what it is, committed with the pointer swapped, and failed.
    table = project_document_content_writer_generations
    with wworld.engine.connect() as connection:
        row = connection.execute(select(table.c.state, table.c.failure_code)).one()
    assert tuple(row) == ("committed", "readback_mismatch")
    committed = wworld.pointer()["publication_id"]  # type: ignore[index]
    # Still unreadable: nothing is admitted and nothing is stacked on it.
    counts = wworld.run()
    assert wworld.head() is None and len(wworld.generations()) == 1
    # Readable again: the next pass validates the pointer whole and admits it.
    wworld.store.tamper.clear()
    counts = wworld.run()
    assert counts["recovery_admitted"] == 1
    assert wworld.head() == committed


def test_an_existing_unequal_object_is_never_overwritten(wworld: WWorld) -> None:
    planted: list[Path] = []

    def plant(path: str) -> None:  # another writer's bytes appear at our object path
        target = wworld.c.x.world.project.workspace / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"not ours\n")
        planted.append(target)

    wworld.store.before_publish["metadata.json"] = plant
    assert wworld.run()["object_conflict"] == 1
    assert planted and planted[0].read_bytes() == b"not ours\n"
    assert wworld.head() is None
    # Found by the stat on the retry (WP-PDI-19: the rebuild reads the written
    # folder's metadata): that one item fails `object_conflict`, its folder is
    # never overwritten nor cited, and the other items publish.
    counts = wworld.run()
    assert counts.get("item_failed_object_conflict") == 1
    assert planted[0].read_bytes() == b"not ours\n"
    assert wworld.head() == wworld.pointer()["publication_id"]  # type: ignore[index]
    folder = planted[0].parent.name
    with wworld.engine.connect() as connection:
        cited = connection.execute(select(project_document_content_objects.c.metadata_path)).all()
    assert all(folder not in row.metadata_path for row in cited)


# --- bindings, eligibility and the promotion policy --------------------------------------


def test_an_unbound_version_is_never_published(wworld: WWorld) -> None:
    dry = wworld.writer().run(PRINCIPAL, dry_run=True, project_id=wworld.project_id)
    everything = dry.counts["item_built"]
    with wworld.engine.connect() as connection:
        target = (
            connection.execute(
                select(project_document_mirror_bindings.c.item_id).where(
                    project_document_mirror_bindings.c.status == "verified"
                )
            )
            .scalars()
            .first()
        )
    assert target is not None
    wworld.set_binding(target, "candidate")
    wworld.run()
    assert target not in wworld.items()
    assert len(wworld.items()) == everything - 1


def test_a_binding_conflict_invalidates_the_object_at_the_next_pass(wworld: WWorld) -> None:
    wworld.run()
    first = wworld.head()
    item = wworld.items()[0]
    wworld.set_binding(item, "conflict")
    counts = wworld.run()
    assert counts["invalidated_binding"] == 1 and counts["published"] == 1
    assert wworld.head() != first
    states = dict(wworld.valid().values())
    assert states[item] == "invalidated"
    served = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
    assert item not in {p.item_id for p in served}
    # The invalidation is not a withholding: verified again, the object is republished.
    wworld.set_binding(item, "verified")
    wworld.run()
    assert dict(wworld.valid().values())[item] == "valid"


def test_a_lost_binding_withdraws_native_passages_before_the_next_pass(
    wworld: WWorld,
) -> None:
    """WP-PDI-4: native CONTENT is served only while its mirror binding still holds
    the exact bytes it was built from; the read query withdraws it at once, before
    the writer's next pass invalidates the object (PDI-PLAT-09 invalidation)."""
    wworld.run()
    item = wworld.items()[0]
    served = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
    assert item in {p.item_id for p in served}
    for status in ("conflict", "revoked", "candidate"):
        wworld.set_binding(item, status)
        served = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
        assert item not in {p.item_id for p in served}, status
    wworld.set_binding(item, "verified")
    served = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
    assert item in {p.item_id for p in served}


def _scored_items(wworld: WWorld, mode: str) -> set[str]:
    """The items a semantic or hybrid passage search answers (synthetic query)."""
    query = "synthetic"
    request = ContentSearchRequest.build(
        project_id=wworld.project_id, query=query, mode=mode, limit=30
    )
    with wworld.engine.begin() as connection:
        result = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=PRINCIPAL,
            grants=None,
            now=None,
            mirror=UnregisteredProjectDocumentMirror(),
            semantic=PassageSemantics(
                model=SEMANTIC_MODEL, for_query=query, query_vector=concept_vector(query)
            ),
        ).content_search(request)
    assert result["mode_applied"] == mode, result["warnings"]
    return {hit["item_id"] for hit in result["hits"]}


def test_a_lost_binding_withdraws_native_passages_from_semantic_and_hybrid(
    wworld: WWorld,
) -> None:
    """WP-PDI-4: the binding guard holds through the semantic candidate select too."""
    wworld.run()
    item = wworld.items()[0]
    index = semantic_index(wworld.engine, ConceptModel())
    assert index.set_enabled(PRINCIPAL, wworld.project_id, enabled=True)
    assert index.run(PRINCIPAL).outcome == "indexed"
    for mode in ("semantic", "hybrid"):
        assert item in _scored_items(wworld, mode), mode
    for status in ("conflict", "revoked", "candidate"):
        wworld.set_binding(item, status)
        for mode in ("semantic", "hybrid"):
            assert item not in _scored_items(wworld, mode), (status, mode)
    wworld.set_binding(item, "verified")
    for mode in ("semantic", "hybrid"):
        assert item in _scored_items(wworld, mode), mode


def test_a_binding_change_between_commit_and_promotion_admits_nothing(
    wworld: WWorld,
) -> None:
    wworld.run(max_documents=1)
    good = wworld.head()
    item = wworld.items()[0]
    writer = wworld.writer(max_documents=1)
    real = writer._admission.admit_written

    def flip(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401
        wworld.set_binding(item, "revoked")
        return real(*args, **kwargs)

    writer._admission.admit_written = flip  # type: ignore[method-assign]
    wworld.c.x.world.clock.tick()
    counts = writer.run(PRINCIPAL, project_id=wworld.project_id).counts
    assert counts["binding_changed"] == 1
    assert wworld.head() == good  # the last good head stays
    committed = [k for k, v in wworld.generations().items() if v == "committed"]
    assert len(committed) == 1
    # The next pass corrects on top of the committed generation; the chain is admitted whole.
    counts2 = wworld.run(max_documents=1)
    assert counts2["published"] == 1
    assert wworld.pointer()["previous_publication_id"] == committed[0]  # type: ignore[index]
    assert dict(wworld.valid().values())[item] == "invalidated"
    assert set(wworld.generations().values()) == {"admitted"}


def test_a_crash_after_commit_is_recovered_without_re_extraction(wworld: WWorld) -> None:
    before = wworld.snapshot()
    writer = wworld.writer()

    def crash(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401
        raise RuntimeError("synthetic crash")

    writer._admission.admit_written = crash  # type: ignore[method-assign]
    counts = writer.run(PRINCIPAL, project_id=wworld.project_id).counts
    assert counts["internal_error"] == 1
    assert wworld.head() is None
    committed = wworld.pointer()["publication_id"]  # type: ignore[index]
    assert wworld.generations() == {committed: "committed"}
    counts = wworld.run()
    assert counts["recovery_admitted"] == 1 and counts["recovered"] == 1
    assert wworld.head() == committed
    assert wworld.snapshot() == before


def test_the_admission_pass_leaves_a_claimed_project_to_the_writer(wworld: WWorld) -> None:
    wworld.run()
    report = wworld.c.x.world.admission.run(PRINCIPAL)
    assert report.counts["content_writer_owned"] == 1
    assert not any(
        key.startswith("content_") and key != "content_writer_owned" for key in report.counts
    )
    wworld.writer().set_claim(PRINCIPAL, wworld.project_id, enabled=False)
    report = wworld.c.x.world.admission.run(PRINCIPAL)
    assert report.counts["content_writer_owned"] == 0


def test_a_released_claim_stops_the_writer(wworld: WWorld) -> None:
    wworld.writer().set_claim(PRINCIPAL, wworld.project_id, enabled=False)
    assert wworld.run() == {"project_not_claimed": 1}
    assert not (wworld.root / "CONTENT").exists()


def test_a_claim_needs_a_registered_project(wworld: WWorld) -> None:
    with pytest.raises(RegistrationRefusedError):
        wworld.writer().set_claim(PRINCIPAL, "prj_notregistered0001", enabled=True)


# --- preconditions, locks and backoff ----------------------------------------------------


def test_a_workspace_that_is_not_direct_is_refused(wworld: WWorld) -> None:
    wworld.mode = "approval"
    assert wworld.run() == {"workspace_not_writable": 1}
    assert not (wworld.root / "CONTENT").exists()


def test_content_disabled_is_refused(wworld: WWorld) -> None:
    world = wworld.c.x.world
    world.admission.set_enabled(PRINCIPAL, world.project_id, PublicationKind.CONTENT, enabled=False)
    assert wworld.run() == {"content_not_enabled": 1}


def test_a_failure_backs_off_and_the_queue_respects_it(wworld: WWorld) -> None:
    wworld.mode = "approval"
    wworld.run()
    writer = wworld.writer()
    wworld.mode = "direct"
    assert dict(writer.run(PRINCIPAL).counts) == {"retry_wait": 1}
    (state,) = writer.status(PRINCIPAL)["projects"]  # type: ignore[misc]
    assert state["failure_code"] == "workspace_not_writable"
    assert state["failures"] == 1
    wworld.c.x.world.clock.tick(3600)
    assert dict(writer.run(PRINCIPAL).counts)["published"] == 1


def test_run_exclusive_refuses_while_the_lock_is_held(wworld: WWorld) -> None:
    with single_flight(wworld.engine, key=PDI_CONTENT_WRITER_LOCK_KEY) as held:
        assert held
        with pytest.raises(ContentWriterLockedError):
            wworld.writer().run_exclusive(PRINCIPAL)


def test_a_pointer_preimage_is_preserved_as_a_file_version(wworld: WWorld) -> None:
    wworld.run(max_documents=1)
    wworld.run(max_documents=1)
    assert (
        wworld.count(
            file_workspace_versions,
            file_workspace_versions.c.cause == "project_documents.content_pointer",
        )
        == 1
    )


def test_the_claim_and_records_are_partitioned_by_principal(wworld: WWorld) -> None:
    wworld.run()
    writer = wworld.writer()
    assert writer.status("prn_someoneelse00001") == {
        "projects": [],
        "budgets": writer.status(PRINCIPAL)["budgets"],
    }
    assert dict(writer.run("prn_someoneelse00001").counts) == {}
    with wworld.engine.connect() as connection:
        kinds = connection.execute(select(project_document_kind_states)).all()
    assert kinds
    # The legacy store composition answers the claim too (the pass's skip).
    with project_document_sessions(wworld.engine)() as session:
        assert session.content_writer_claimed(PRINCIPAL, wworld.project_id)
        assert not session.content_writer_claimed("prn_someoneelse00001", wworld.project_id)


# --- cycle 2: whole-chain admission, stacking, row cap, records, lease ---------------------


def _crash_once(writer: ProjectDocumentContentWriter) -> None:
    """The next admission raises (a crash between commit and admission); later ones run."""
    real = writer._admission.admit_written

    def crash(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401
        writer._admission.admit_written = real  # type: ignore[method-assign]
        raise RuntimeError("synthetic crash")

    writer._admission.admit_written = crash  # type: ignore[method-assign]


def _rows(wworld: WWorld) -> dict[str, int]:
    table = project_document_content_writer_generations
    with wworld.engine.connect() as connection:
        rows = connection.execute(select(table.c.publication_id, table.c.rows)).all()
    return {row.publication_id: row.rows for row in rows}


def test_a_chain_admission_can_reach_only_partly_is_admitted_not_at_all(
    wworld: WWorld,
) -> None:
    """M1: a prefix is never activated under a policy that checked the whole chain."""
    wworld.admission_settings = AdmissionSettings(
        retry_base_seconds=900, content=ContentLimits(generations_per_pass=1)
    )
    writer = wworld.writer(max_documents=1)
    _crash_once(writer)
    wworld.c.x.world.clock.tick()
    assert writer.run(PRINCIPAL, project_id=wworld.project_id).counts["internal_error"] == 1
    (first,) = wworld.generations()
    (item,) = wworld.items()
    wworld.set_binding(item, "conflict")
    # The recovery is refused by the policy; the corrective generation is stacked,
    # and the two-generation chain is more than one admission pass reaches.
    counts = wworld.run(max_documents=1)
    assert counts["recovery_binding_changed"] == 1 and counts["chain_too_large"] == 1
    assert wworld.head() is None
    assert wworld.valid() == {}
    assert len(wworld.generations()) == 2
    assert wworld.pointer()["previous_publication_id"] == first  # type: ignore[index]


def test_only_the_policy_refusal_stacks_a_corrective_generation(wworld: WWorld) -> None:
    """M2: any other refusal of the recovery stops the pass; nothing is stacked."""
    writer = wworld.writer(max_documents=1)
    _crash_once(writer)
    wworld.c.x.world.clock.tick()
    writer.run(PRINCIPAL, project_id=wworld.project_id)
    before = (wworld.generations(), wworld.pointer())
    writer = wworld.writer(max_documents=1)
    writer._admission.admit_written = (  # type: ignore[method-assign]
        lambda *args, **kwargs: "publication_too_large"
    )
    wworld.c.x.world.clock.tick()
    counts = writer.run(PRINCIPAL, project_id=wworld.project_id).counts
    assert counts["publication_too_large"] == 1
    assert counts["item_built"] == 0
    assert (wworld.generations(), wworld.pointer()) == before
    (state,) = writer.status(PRINCIPAL)["projects"]  # type: ignore[misc]
    assert state["failure_code"] == "publication_too_large"


def test_pointer_advanced_after_admission_is_progress_not_a_failure(wworld: WWorld) -> None:
    writer = wworld.writer()
    real = writer._admission.admit_written

    def advanced(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401
        real(*args, **kwargs)
        return "admitted_pointer_advanced"

    writer._admission.admit_written = advanced  # type: ignore[method-assign]
    wworld.c.x.world.clock.tick()
    counts = writer.run(PRINCIPAL, project_id=wworld.project_id).counts
    assert counts["published_pointer_advanced"] == 1
    (state,) = writer.status(PRINCIPAL)["projects"]  # type: ignore[misc]
    assert (state["failures"], state["failure_code"], state["next_attempt_at"]) == (0, None, None)
    assert set(wworld.generations().values()) == {"admitted"}


def test_bulk_invalidation_is_split_under_the_row_cap(wworld: WWorld) -> None:
    """M3: no generation carries more rows than the cap; invalidations come first."""
    wworld.run()
    (first,) = wworld.generations()
    items = wworld.items()
    assert len(items) >= 3
    for item in items[:3]:
        wworld.set_binding(item, "conflict")
    for _ in range(4):
        wworld.run(max_rows=2, max_documents=1)
    later = {k: v for k, v in _rows(wworld).items() if k != first}
    assert len(later) == 2 and max(later.values()) <= 2
    states = dict(wworld.valid().values())
    assert {states[item] for item in items[:3]} == {"invalidated"}
    assert set(wworld.generations().values()) == {"admitted"}
    assert wworld.head() == wworld.pointer()["publication_id"]  # type: ignore[index]


def test_a_pointer_created_between_stat_and_create_is_a_pointer_conflict(
    wworld: WWorld,
) -> None:
    planted = b'{"synthetic": "another writer"}'

    def create(path: str) -> None:
        target = wworld.root / "CONTENT" / "manifest.json"
        target.write_bytes(planted)

    wworld.store.before_publish["CONTENT/manifest.json"] = create
    counts = wworld.run()
    assert counts["pointer_conflict"] == 1
    assert (wworld.root / "CONTENT" / "manifest.json").read_bytes() == planted
    assert wworld.head() is None


def test_an_unreached_record_never_wedges_the_next_generation(wworld: WWorld) -> None:
    """m1: a committed record off the chain is forgotten, not a successor conflict."""
    writer = wworld.writer()
    _crash_once(writer)
    wworld.c.x.world.clock.tick()
    writer.run(PRINCIPAL, project_id=wworld.project_id)
    (stale,) = wworld.generations()
    (wworld.root / "CONTENT" / "manifest.json").unlink()  # the operator removed the pointer
    wworld.set_binding(wworld.items()[0], "candidate")  # so the next generation differs
    counts = wworld.run()
    assert counts["published"] == 1
    assert stale not in wworld.generations()
    assert wworld.head() == wworld.pointer()["publication_id"]  # type: ignore[index]


def test_only_the_approved_workspace_is_written(wworld: WWorld) -> None:
    assert wworld.run(workspace_id="other") == {"workspace_not_approved": 1}
    assert not (wworld.root / "CONTENT").exists()


def test_objects_are_written_without_the_workspace_lock_and_a_lost_session_is_recorded(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """m6: the lock covers only the envelope and the pointer; the preimage is never lost."""
    wworld.run(max_documents=1)
    free: list[bool] = []

    def probe(_: str) -> None:
        with wworld.engine.connect() as connection:
            key = workspace_lock_key("mcp")
            free.append(
                bool(connection.execute(select(func.pg_try_advisory_lock(key))).scalar_one())
            )
            connection.execute(select(func.pg_advisory_unlock(key)))

    wworld.store.before_publish["metadata.json"] = probe
    real = SqlProjectDocumentContentWriterStore.mark_published
    failed: list[bool] = []

    def lose(self: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if not failed:
            failed.append(True)
            raise SQLAlchemyError("synthetic lost session")
        real(self, *args, **kwargs)

    monkeypatch.setattr(SqlProjectDocumentContentWriterStore, "mark_published", lose)
    counts = wworld.run(max_documents=1)
    assert free == [True]
    assert failed and counts["published"] == 1
    assert (
        wworld.count(
            file_workspace_versions,
            file_workspace_versions.c.cause == "project_documents.content_pointer",
        )
        == 1
    )
    assert set(wworld.generations().values()) == {"admitted"}


def test_a_live_lease_is_never_taken_over(wworld: WWorld) -> None:
    """m8: another pass's live lease is left alone; an expired one is recovered."""
    table = project_document_content_writer_states
    now = wworld.c.x.world.clock()
    with wworld.engine.begin() as connection:
        connection.execute(update(table).values(lease_until=now + timedelta(hours=1)))
    assert wworld.run() == {"lease_held": 1}
    assert wworld.generations() == {} and wworld.head() is None
    with wworld.engine.connect() as connection:
        lease = connection.execute(select(table.c.lease_until)).scalar_one()
    assert lease == now + timedelta(hours=1)
    with wworld.engine.begin() as connection:
        connection.execute(update(table).values(lease_until=now - timedelta(seconds=1)))
    counts = wworld.run()
    assert counts["lease_recovered"] == 1 and counts["published"] == 1


def test_the_build_key_does_not_depend_on_the_session_time_zone(wworld: WWorld) -> None:
    """m7: the classification marker is UTC epoch text, not the session's rendering."""
    keys = []
    for zone in ("UTC", "America/New_York"):
        with wworld.engine.begin() as connection:
            connection.exec_driver_sql(f"SET LOCAL TIME ZONE '{zone}'")
            found = SqlProjectDocumentContentWriterStore(connection).candidates(
                PRINCIPAL, wworld.project_id
            )
            keys.append(sorted(c.build_key for c in found))
    assert keys[0] and keys[0] == keys[1]


def test_a_promoted_object_no_longer_current_still_needs_its_binding(wworld: WWorld) -> None:
    """m3: every object a chain makes valid is checked, current or not."""
    writer = wworld.writer(max_documents=1)
    _crash_once(writer)
    wworld.c.x.world.clock.tick()
    writer.run(PRINCIPAL, project_id=wworld.project_id)
    (item,) = wworld.items()
    wworld.set_binding(item, "conflict")
    with wworld.engine.begin() as connection:  # the item moved on to another version
        connection.execute(
            update(project_document_current)
            .where(project_document_current.c.item_id == item)
            .values(source_etag='"{SYNTH-MOVED},9"')
        )
    counts = wworld.run(max_documents=1)
    assert counts["recovery_binding_changed"] == 1
    assert dict(wworld.valid().values()).get(item) == "invalidated"
    assert set(wworld.generations().values()) == {"admitted"}


def test_a_generation_over_half_the_unit_budget_is_never_written(wworld: WWorld) -> None:
    counts = wworld.run(max_bytes=1, max_unit_bytes=2)
    assert counts["publication_too_large"] == 1 and "published" not in counts
    assert not (wworld.root / "CONTENT" / "manifest.json").exists()
    assert wworld.generations() == {}


def test_an_equal_object_created_meanwhile_is_reused(wworld: WWorld) -> None:
    """m6: objects are written without the lock; an equal file created meanwhile is ours."""

    def stop(_: str) -> None:
        raise RuntimeError("synthetic stop before the envelope")

    wworld.store.before_publish["/publication.json"] = stop
    wworld.run()
    base = wworld.root / "CONTENT"
    target = next(base.rglob("metadata.json"))
    data = target.read_bytes()
    target.unlink()

    def recreate(path: str) -> None:  # another pass writes the same bytes first
        target.write_bytes(data)

    wworld.store.before_publish["metadata.json"] = recreate
    counts = wworld.run()
    assert counts["published"] == 1, counts
    assert target.read_bytes() == data


# --- WP-PDI-13 F1: the time budget bounds object writing ------------------------------


class FakeMonotonic:
    """The pass's monotonic clock: only the slow store (or a test) advances it."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class SlowStore(FaultyStore):
    """Every publish costs `write_seconds` and every download `read_seconds` (a NAS)."""

    def __init__(self, inner: Any, clock: FakeMonotonic) -> None:  # noqa: ANN401
        super().__init__(inner)
        self.clock = clock
        self.write_seconds = 1.0
        self.read_seconds = 0.25
        #: Called with each path just before it is published (after its cost).
        self.on_publish: Callable[[str], None] | None = None

    def publish_upload(self, upload_id: str, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        self.clock.now += self.write_seconds
        if self.on_publish is not None:
            self.on_publish(path)
        return super().publish_upload(upload_id, path, **kwargs)

    def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        self.clock.now += self.read_seconds
        return super().open_download(path, **kwargs)


def _timed(wworld: WWorld) -> tuple[FakeMonotonic, SlowStore]:
    clock = FakeMonotonic()
    store = SlowStore(wworld.c.x.world.mcp_store, clock)
    wworld.store = store
    return clock, store


def _timed_run(wworld: WWorld, clock: FakeMonotonic, **overrides: Any) -> dict[str, int]:  # noqa: ANN401
    wworld.c.x.world.clock.tick()
    writer = ProjectDocumentContentWriter(
        sessions=content_writer_sessions(wworld.engine),
        stores=wworld.stores,
        admission=wworld.admission(),
        write_mode=lambda ws: "direct" if ws == "mcp" else "read_only",
        settings=ContentWriterSettings(**overrides),
        clock=wworld.c.x.world.clock,
        monotonic=clock,
    )
    return dict(writer.run(PRINCIPAL, project_id=wworld.project_id).counts)


def _object_paths(paths: list[str]) -> set[str]:
    """The object folders among published paths (`LIBRARIES/<library>/<object>`)."""
    found = set()
    for path in paths:
        tail = path.rsplit("/CONTENT/", 1)[-1]
        if tail.startswith("LIBRARIES/"):
            found.add(tail.rsplit("/", 1)[0])
    return found


def _assert_publish_integrity(wworld: WWorld) -> None:
    """A valid publish or none: the pointer is the admitted head, every row's object exists."""
    pointer, head = wworld.pointer(), wworld.head()
    if pointer is None:
        assert head is None
        return
    assert pointer["publication_id"] == head
    assert set(wworld.generations().values()) == {"admitted"}
    passages = wworld.admission().current_passages(PRINCIPAL, wworld.project_id, limit=500)
    assert {p.item_id for p in passages} == {
        item for item, status in wworld.valid().values() if status == "valid"
    }


def _resume(wworld: WWorld, clock: FakeMonotonic, **overrides: Any) -> None:  # noqa: ANN401
    for _ in range(50):
        counts = _timed_run(wworld, clock, **overrides)
        _assert_publish_integrity(wworld)
        if not counts.get("published"):
            break
    valid = {item for item, status in wworld.valid().values() if status == "valid"}
    assert valid == set(wworld.items())


def test_the_time_budget_bounds_object_writing_on_a_slow_store(wworld: WWorld) -> None:
    """F1: the deadline is checked before every object, not only between phases."""
    clock, store = _timed(wworld)
    store.write_seconds, store.read_seconds = 2.0, 0.1
    seconds = 24.0  # the projection defers the later synthetic objects
    counts = _timed_run(wworld, clock, max_seconds=seconds)
    built = counts["item_built"]
    written = _object_paths(store.published)
    assert counts["published"] == 1, counts
    assert counts["write_budget_exhausted"] == 1
    assert 1 <= len(written) < built
    assert counts["items_deferred"] == built - len(written)
    # Each object is written only while its write, its read and the publish
    # tail (the admission's reads included) still fit the budget.
    assert clock.now <= seconds, (clock.now, counts)
    assert len(wworld.valid()) == len(written)
    _assert_publish_integrity(wworld)
    _resume(wworld, clock, max_seconds=seconds)


@pytest.mark.parametrize("seconds", [20.0, 40.0, 60.0])
def test_reads_as_slow_as_writes_keep_the_whole_pass_within_its_bound(
    wworld: WWorld, seconds: float
) -> None:
    """Corrective cycle 1: on a NAS a read costs what a write does.

    The admission reads every written object back, so the publish tail is
    charged before each object is written. With exact per-file costs (as in
    this fake) the pass ends within `max_seconds` whenever the projection let a
    second object through; the documented bound otherwise is `max_seconds` plus
    one object's write and read plus the fixed tail (`TAIL_FILES`).
    """
    clock, store = _timed(wworld)
    store.write_seconds, store.read_seconds = 2.0, 2.0
    counts = _timed_run(wworld, clock, max_seconds=seconds)
    written = _object_paths(store.published)
    built = counts["item_built"]
    assert counts["published"] == 1, counts
    assert counts.get("items_deferred", 0) == built - len(written)
    per_file = store.write_seconds + store.read_seconds  # a write and its digest readback
    files = 2  # every synthetic object has two files
    bound = seconds + 2 * files * per_file + TAIL_FILES * per_file
    assert clock.now <= bound, (clock.now, counts)
    if len(written) > 1:
        assert clock.now <= seconds, (clock.now, counts)
    assert len(wworld.valid()) == len(written)
    _assert_publish_integrity(wworld)
    _resume(wworld, clock, max_seconds=10_000.0)


def test_an_unbounded_budget_writes_everything_in_one_pass(wworld: WWorld) -> None:
    clock, store = _timed(wworld)
    counts = _timed_run(wworld, clock, max_seconds=10_000.0)
    assert counts["published"] == 1 and "items_deferred" not in counts
    assert len(_object_paths(store.published)) == counts["item_built"]


_PHASES = ["plan", "built", "first_object", "delta", "registry", "envelope", "pointer"]


@pytest.mark.parametrize("phase", _PHASES)
def test_the_budget_hit_at_any_phase_leaves_a_valid_publish_or_none(
    wworld: WWorld, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1: wherever the time runs out, the pass stops at a safe boundary and the next resumes."""
    clock, store = _timed(wworld)
    store.write_seconds = store.read_seconds = 0.0
    seconds = 100.0
    jumped: list[str] = []

    def jump() -> None:
        if not jumped:
            jumped.append(phase)
            # Planning stops at its share of the budget (`WRITE_SHARE`); every
            # later phase is hit past the whole budget.
            clock.now += (0.6 if phase == "plan" else 10) * seconds

    suffix = {
        "delta": "/content-delta.jsonl",
        "registry": "/registry.json",
        "envelope": "/publication.json",
        "pointer": "/CONTENT/manifest.json",
    }

    def on_publish(path: str) -> None:
        if (phase == "first_object" and "/LIBRARIES/" in path) or (
            phase in suffix and path.endswith(suffix[phase])
        ):
            jump()

    store.on_publish = on_publish
    if phase == "plan":
        real = SqlProjectDocumentContentWriterStore.candidates

        def candidates(self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            jump()
            return real(self, *args, **kwargs)

        monkeypatch.setattr(SqlProjectDocumentContentWriterStore, "candidates", candidates)
    if phase == "built":
        # Every item is built, then the budget is spent before the first write.
        generation = ProjectDocumentContentWriter._generation

        def after_build(self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            jump()
            return generation(self, *args, **kwargs)

        monkeypatch.setattr(ProjectDocumentContentWriter, "_generation", after_build)
    counts = _timed_run(wworld, clock, max_seconds=seconds)
    assert jumped == [phase]
    _assert_publish_integrity(wworld)
    if phase == "plan":
        # Past the write deadline before building: nothing built, nothing
        # written; every candidate waits.
        assert "published" not in counts and counts["items_deferred"] >= 1
        assert wworld.pointer() is None and not store.published
    elif phase in ("built", "first_object"):
        # The first object is finished (a pass always progresses), the rest
        # deferred with their rows.
        assert counts["published"] == 1
        assert len(_object_paths(store.published)) == 1
        assert counts["items_deferred"] == counts["item_built"] - 1
        assert len(wworld.valid()) == 1
    else:
        # Every object was already on disk: the bounded tail completes the publish.
        assert counts["published"] == 1 and "items_deferred" not in counts
        assert len(wworld.valid()) == counts["item_built"]
    monkeypatch.undo()
    store.on_publish = None
    _resume(wworld, clock, max_seconds=seconds)


# --- WP-PDI-19: the CONTENT writer stall (unadmissible generation) ------------------------


class Restager:
    """Re-stages one item's extraction as a new attempt (the pass-deadline flapping).

    A synthetic stand-in for WP-PDI-10 re-extracting the same unchanged bytes:
    each `stage` is a new staged attempt with the first `count` of the item's
    original passages (plus, with `extra`, one more synthetic passage), and the
    given coverage, inspected units and gaps. Its classification job follows
    the attempt (its input marker), so only the passages change the payload.
    Every item bound to the same bytes follows (`shared` of them).
    """

    EXTRA = "synthetic-extra-passage"

    def __init__(self, wworld: WWorld) -> None:
        self.w = wworld
        jobs, bindings = project_document_extraction_jobs, project_document_mirror_bindings
        with wworld.engine.connect() as connection:
            found = connection.execute(
                select(bindings.c.item_id, jobs.c.sha256, jobs.c.extractor_id, jobs.c.passages)
                .join(jobs, jobs.c.sha256 == bindings.c.sha256)
                .where(jobs.c.staged_attempt.is_not(None))
                .order_by(jobs.c.passages.desc(), bindings.c.item_id)
            ).all()
            row = next(r for r in found if r.passages >= 2)
            self.item, self.sha, self.extractor = row.item_id, row.sha256, row.extractor_id
            #: Every item bound to the same bytes is re-staged with it.
            self.shared = len({r.item_id for r in found if r.sha256 == self.sha})
            passages = project_document_extraction_passages
            # The stored `search_vector` is generated (WP-NIX-2): a re-insert
            # copies every other column and lets the database compute it.
            self.rows = [
                {k: v for k, v in r._mapping.items() if k != "search_vector"}
                for r in connection.execute(
                    select(passages).where(*self._key(passages)).order_by(passages.c.ordinal)
                )
            ]
        self.full = len(self.rows)

    def _key(self, table: Any) -> tuple[Any, ...]:  # noqa: ANN401
        return (table.c.sha256 == self.sha, table.c.extractor_id == self.extractor)

    def stage(
        self,
        count: int,
        *,
        coverage: str = "partial",
        gaps: tuple[str, ...] = (),
        inspected: int | None = None,
        extra: bool = False,
        variant: str = "",
    ) -> None:
        passages, jobs = project_document_extraction_passages, project_document_extraction_jobs
        rows = [dict(r) for r in self.rows[:count]]
        for row in rows:  # other text at the same locators (another payload)
            row["text"] += variant
            row["char_count"] = len(row["text"])
        if extra:
            rows.append(
                {
                    **self.rows[-1],
                    "ordinal": len(self.rows) + 1,
                    "locator": self.EXTRA,
                    "text": "SYNTHETIC LATER PAGE",
                    "char_count": 20,
                }
            )
        with self.w.engine.begin() as connection:
            attempt = (
                connection.execute(select(jobs.c.attempts).where(*self._key(jobs))).scalar_one() + 1
            )
            connection.execute(passages.delete().where(*self._key(passages)))
            connection.execute(insert(passages), rows)
            connection.execute(
                update(jobs)
                .where(*self._key(jobs))
                .values(
                    attempts=attempt,
                    staged_attempt=attempt,
                    passages=len(rows),
                    coverage=coverage,
                    gaps=list(gaps),
                    inspected_units=inspected,
                )
            )
            classification = project_document_classification_jobs
            connection.execute(
                update(classification)
                .where(*self._key(classification))
                .values(input_marker=f"content:{attempt}")
            )

    def valid(self) -> list[str]:
        """This item's stored objects that are valid now."""
        return sorted(
            key
            for key, (item, status) in self.w.valid().items()
            if item == self.item and status == "valid"
        )


def _delta_rows(wworld: WWorld, publication: str) -> list[dict[str, Any]]:
    path = wworld.root / contract.publication_prefix(PublicationKind.CONTENT, publication)
    lines = (path / contract.CONTENT_DELTA).read_text().splitlines()
    return [json.loads(line) for line in lines]


@pytest.mark.parametrize("folder", ["written", "lost"])
def test_a_rebuild_of_a_stored_key_cites_the_stored_metadata(wworld: WWorld, folder: str) -> None:
    """Same payload, other gaps: the upsert cites the stored metadata, never the rebuild's.

    `lost`: the stored object's metadata file is gone from the workspace, so
    nothing can be adopted from it; the catalog's own record is still cited.
    """
    stager = Restager(wworld)
    worse = stager.full - 1
    stager.stage(worse, gaps=("pages 9-10",), inspected=worse)
    wworld.run()
    (key,) = stager.valid()
    with wworld.engine.connect() as connection:
        stored = connection.execute(
            select(project_document_content_objects.c.metadata_sha256).where(
                project_document_content_objects.c.version_key == key
            )
        ).scalar_one()
    wworld.set_binding(stager.item, "conflict")
    assert wworld.run()["published"] == 1
    assert stager.valid() == []
    wworld.set_binding(stager.item, "verified")
    if folder == "lost":
        for path in (wworld.root / "CONTENT").rglob(f"{key}/metadata.json"):
            path.unlink()
    # The same passages again, under another attempt with other deadline gaps.
    stager.stage(worse, gaps=("pages 8-10",), inspected=worse - 1)
    counts = wworld.run()
    assert counts.get("published") == 1, counts
    assert stager.valid() == [key]
    head = wworld.head()
    assert head is not None and wworld.pointer()["publication_id"] == head  # type: ignore[index]
    (row,) = [r for r in _delta_rows(wworld, head) if r["item_id"] == stager.item]
    assert (row["operation"], row["metadata_sha256"]) == ("upsert", stored)
    assert set(wworld.generations().values()) == {"admitted"}


@pytest.mark.parametrize("record", ["kept", "forgotten"])
def test_a_rebuild_over_a_written_folder_adopts_its_metadata(wworld: WWorld, record: str) -> None:
    """Written but never stored (no envelope yet): the rebuild adopts the folder's metadata.

    `forgotten`: no build record names the folder any more (review R1 N1); the
    folder alone is enough to adopt it, never a per-pass `object_conflict`.
    """
    stager = Restager(wworld)
    worse = stager.full - 1
    stager.stage(worse, gaps=("pages 9-10",), inspected=worse)

    def stop(_: str) -> None:
        raise RuntimeError("synthetic stop before the envelope")

    wworld.store.before_publish["/publication.json"] = stop
    wworld.run()
    assert wworld.head() is None
    written = {
        path.parent.name: path.read_bytes()
        for path in (wworld.root / "CONTENT").rglob("metadata.json")
        if stager.item in str(path)
    }
    assert written
    if record == "forgotten":
        with wworld.engine.begin() as connection:
            connection.execute(
                project_document_content_writer_items.delete().where(
                    project_document_content_writer_items.c.version_key.in_(list(written))
                )
            )
    # The same passages, re-staged with other deadline gaps: same keys, other metadata.
    stager.stage(worse, gaps=("pages 8-10",), inspected=worse - 1)
    counts = wworld.run()
    assert counts.get("published") == 1, counts
    for folder, data in written.items():
        (path,) = (wworld.root / "CONTENT").rglob(f"{folder}/metadata.json")
        assert path.read_bytes() == data  # never rewritten
    with wworld.engine.connect() as connection:
        cited = {
            row.metadata_path.rsplit("/", 2)[-2]: row.metadata_sha256
            for row in connection.execute(
                select(
                    project_document_content_objects.c.metadata_path,
                    project_document_content_objects.c.metadata_sha256,
                )
            )
        }
    for folder, data in written.items():
        assert cited[folder] == contract.sha256_hex(data)


def test_a_flapping_partial_extraction_never_supersedes(wworld: WWorld) -> None:
    """A rebuild that loses a passage and a page keeps the valid object; no delta, no rebuild."""
    stager = Restager(wworld)
    wworld.run()
    (better,) = stager.valid()
    head = wworld.head()
    worse = stager.full - 1
    stager.stage(worse, gaps=(f"pages {stager.full}-{stager.full}",), inspected=worse)
    counts = wworld.run()
    assert counts.get("items_kept") == stager.shared, counts
    assert "published" not in counts
    assert stager.valid() == [better]
    assert wworld.head() == head
    # Recorded once: the same staged input is never rebuilt while the item has a valid object.
    counts = wworld.run()
    assert counts.get("item_kept") == stager.shared and "item_built" not in counts, counts
    assert stager.valid() == [better] and wworld.head() == head
    with wworld.engine.connect() as connection:
        reasons = connection.execute(
            select(project_document_content_writer_items.c.reason).where(
                project_document_content_writer_items.c.item_id == stager.item
            )
        ).scalars()
        assert "kept_not_more_complete" in set(reasons)


def test_a_strictly_more_complete_rebuild_supersedes_and_a_regression_never_does(
    wworld: WWorld,
) -> None:
    """The production flap (2 -> 3 -> 2 passages), then a later, better extraction."""
    stager = Restager(wworld)
    worse = stager.full - 1
    stager.stage(worse, gaps=("pages 3-5",), inspected=worse)
    wworld.run()
    (partial,) = stager.valid()
    stager.stage(stager.full, gaps=("pages 5-5",), inspected=stager.full)
    assert wworld.run().get("published") == 1
    (fuller,) = stager.valid()
    assert fuller != partial
    # The regression rebuilds the stored key with other gaps: kept, nothing written.
    stager.stage(worse, gaps=("pages 3-6",), inspected=worse)
    counts = wworld.run()
    assert counts.get("items_kept") == stager.shared and "published" not in counts, counts
    assert stager.valid() == [fuller]
    # A later extraction with no deadline gap and one more passage supersedes.
    stager.stage(
        stager.full, coverage="complete_for_profile", inspected=stager.full + 1, extra=True
    )
    counts = wworld.run()
    assert counts.get("published") == 1, counts
    (complete,) = stager.valid()
    assert complete not in (partial, fuller)
    assert set(wworld.generations().values()) == {"admitted"}
    assert wworld.head() == wworld.pointer()["publication_id"]  # type: ignore[index]


def _commit_the_production_refusal(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch, *, keep_defect: bool = False
) -> tuple[Restager, str, str]:
    """Reproduce cnt_5ffb59: a committed generation re-upserting a stored key with new metadata.

    The writer before WP-PDI-19 wrote it; here the old behaviour is forced for
    one pass (supersede on any rebuild, cite the rebuild's metadata). Returns
    the restager, the admitted head and the refused generation id.
    """
    import my_pa.application.project_document_content_writer as module

    stager = Restager(wworld)
    worse = stager.full - 1
    stager.stage(worse, gaps=("pages 3-5",), inspected=worse)
    wworld.run()
    (stale,) = stager.valid()
    stager.stage(stager.full, inspected=stager.full)
    wworld.run()
    head = wworld.head()
    assert head is not None
    stager.stage(worse, gaps=("pages 3-4",), inspected=worse + 1)
    monkeypatch.setattr(module, "more_complete", lambda new, old: True, raising=False)
    original = ProjectDocumentContentWriter._generation

    def legacy(self: Any, context: Any, ops: Any, new_objects: Any) -> Any:  # noqa: ANN401
        forged = [
            replace(op, metadata_sha256="b" * 64)
            if op.operation == "upsert" and op.version_key == stale
            else op
            for op in ops
        ]
        return original(self, context, forged, new_objects)

    monkeypatch.setattr(ProjectDocumentContentWriter, "_generation", legacy)
    counts = wworld.run()
    if not keep_defect:
        monkeypatch.undo()
    assert counts.get("object_mismatch") == 1, counts
    refused = wworld.pointer()["publication_id"]  # type: ignore[index]
    assert refused != head and wworld.head() == head
    assert wworld.generations()[refused] == "committed"
    # Before WP-PDI-19 every later pass refused it again: a permanent block.
    return stager, head, refused


def test_a_refused_committed_head_is_abandoned_and_the_next_generation_chains_on_the_admitted_head(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    stager, head, refused = _commit_the_production_refusal(wworld, monkeypatch)
    # More work waits (as the ~2,095 items in production): another item's binding broke.
    other = next(item for item in wworld.items() if item != stager.item)
    wworld.set_binding(other, "conflict")
    dry = wworld.writer().run(PRINCIPAL, dry_run=True, project_id=wworld.project_id)
    assert dry.counts["would_abandon"] == 1, dry.counts
    (plan,) = dry.plan
    assert (plan["predecessor"], plan["abandoned"]) == (head, [refused])
    counts = wworld.run()
    assert counts.get("published") == 1 and counts.get("head_abandoned") == 1, counts
    new = wworld.head()
    assert new == plan["publication_id"]
    pointer = wworld.pointer()
    assert pointer is not None
    assert (pointer["publication_id"], pointer["previous_publication_id"]) == (new, head)
    assert wworld.generations() == {
        **{k: "admitted" for k, v in wworld.generations().items() if v == "admitted"},
        refused: "refused",
    }
    with wworld.engine.connect() as connection:
        code = connection.execute(
            select(project_document_content_writer_generations.c.failure_code).where(
                project_document_content_writer_generations.c.publication_id == refused
            )
        ).scalar_one()
        preserved = connection.execute(
            select(func.count())
            .select_from(file_workspace_versions)
            .where(file_workspace_versions.c.cause == "project_documents.content_pointer")
        ).scalar_one()
    assert code == "object_mismatch" and preserved >= 1
    assert dict(wworld.valid().values())[other] == "invalidated"
    assert len(stager.valid()) == 1
    (state,) = wworld.writer().status(PRINCIPAL)["projects"]  # type: ignore[misc]
    assert (state["failures"], state["failure_code"]) == (0, None)
    # The refused generation is never re-admitted and never wedges the chain.
    again = wworld.run()
    assert again.get("idle") == 1 and "head_abandoned" not in again, again
    assert wworld.generations()[refused] == "refused"


def test_an_abandoned_head_with_nothing_to_publish_points_back_at_the_admitted_head(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, head, refused = _commit_the_production_refusal(wworld, monkeypatch)
    counts = wworld.run()
    assert counts.get("head_restored") == 1, counts
    assert wworld.head() == head
    assert wworld.pointer()["publication_id"] == head  # type: ignore[index]
    assert wworld.generations()[refused] == "refused"
    table = project_document_kind_states
    with wworld.engine.connect() as connection:
        failure = connection.execute(
            select(table.c.failure_code).where(table.c.kind == PublicationKind.CONTENT.value)
        ).scalar_one()
    assert failure is None  # the admission's recorded refusal is cleared
    again = wworld.run()
    assert again.get("idle") == 1 and "head_abandoned" not in again, again


def test_a_refused_generation_planned_again_is_never_published_or_admitted(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R1 B1: the same rows over the same head are the refused generation's id."""
    stager, head, refused = _commit_the_production_refusal(wworld, monkeypatch, keep_defect=True)
    published = list(wworld.store.published)
    counts = wworld.run()  # the writer defect persists: it plans the refused rows again
    monkeypatch.undo()
    assert counts.get("refused_repeat") == 1 and "published" not in counts, counts
    assert wworld.head() == head
    assert wworld.pointer()["publication_id"] == head  # type: ignore[index]
    assert not any(refused in path for path in wworld.store.published[len(published) :])
    table = project_document_content_writer_generations
    with wworld.engine.connect() as connection:
        row = connection.execute(
            select(table.c.state, table.c.failure_code).where(table.c.publication_id == refused)
        ).one()
    assert (row.state, row.failure_code) == ("refused", "object_mismatch")
    (state,) = wworld.writer().status(PRINCIPAL)["projects"]  # type: ignore[misc]
    assert state["failure_code"] == "refused_repeat"
    dry = wworld.writer().run(PRINCIPAL, dry_run=True, project_id=wworld.project_id)
    assert "would_repeat_refused" not in dry.counts  # the defect is gone: kept, nothing to do
    again = wworld.run()
    assert "published" not in again and "refused_repeat" not in again, again
    assert wworld.generations()[refused] == "refused" and wworld.head() == head
    assert len(stager.valid()) == 1


def test_a_refusal_recorded_for_another_pointer_is_never_abandoned(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R1 N2: live abandonment needs the failure of this pointer version."""
    _, head, refused = _commit_the_production_refusal(wworld, monkeypatch)
    writer = wworld.writer()
    real = writer._admission.admit_written
    table = project_document_kind_states

    def elsewhere(*args: Any, **kwargs: Any) -> str:  # noqa: ANN401
        outcome = real(*args, **kwargs)
        with wworld.engine.begin() as connection:  # another pass's failure, meanwhile
            connection.execute(
                update(table)
                .where(table.c.kind == PublicationKind.CONTENT.value)
                .values(failure_publication_id="cnt_" + "9" * 64)
            )
        return outcome

    writer._admission.admit_written = elsewhere  # type: ignore[method-assign]
    wworld.c.x.world.clock.tick()
    counts = writer.run(PRINCIPAL, project_id=wworld.project_id).counts
    assert counts.get("object_mismatch") == 1 and "head_abandoned" not in counts, counts
    assert wworld.generations()[refused] == "committed"
    assert wworld.pointer()["publication_id"] == refused and wworld.head() == head  # type: ignore[index]


def test_a_stored_key_is_compared_as_stored_not_as_rebuilt(wworld: WWorld) -> None:
    """Review R1 N1: a stored key's completeness is the stored object's, not the rebuild's."""
    stager = Restager(wworld)
    stager.stage(stager.full, inspected=1, variant=" (a)")
    wworld.run()
    (first,) = stager.valid()
    stager.stage(stager.full, inspected=2, variant=" (b)")
    assert wworld.run().get("published") == 1  # same locators, one more page inspected
    (second,) = stager.valid()
    assert second != first
    # The first payload again, now claiming three pages; its folder is gone, so
    # nothing on disk says it was stored with one.
    for path in (wworld.root / "CONTENT").rglob(f"{first}/metadata.json"):
        path.unlink()
    stager.stage(stager.full, inspected=3, variant=" (a)")
    counts = wworld.run()
    assert counts.get("items_kept") == stager.shared and "published" not in counts, counts
    assert stager.valid() == [second]


def test_a_refused_record_never_moves_back_to_committed_or_admitted(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R1 B1(b): the store itself keeps `refused` and its code."""
    _, _, refused = _commit_the_production_refusal(wworld, monkeypatch)
    assert wworld.run().get("head_restored") == 1
    now = wworld.c.x.world.clock.now
    with content_writer_sessions(wworld.engine)() as session:
        for state in ("committed", "admitted", "staged"):
            session.set_generation_state(
                PRINCIPAL, wworld.project_id, refused, state, now, pointer_version="fv1_synthetic"
            )
    table = project_document_content_writer_generations
    with wworld.engine.connect() as connection:
        row = connection.execute(
            select(table.c.state, table.c.failure_code).where(table.c.publication_id == refused)
        ).one()
    assert (row.state, row.failure_code) == ("refused", "object_mismatch")


# --- WP-PDI-20: a growing resumable partial republishes every K pages ---------------------


def test_a_growing_partial_publishes_every_k_pages_and_its_completion_supersedes(
    wworld: WWorld,
) -> None:
    """Pages still `pending`: the object is replaced only K pages on, or on completion."""
    stager = Restager(wworld)
    every = 5
    total = 40
    worse = stager.full - 1
    stager.stage(worse, gaps=(f"pages 2-{total}: pending",), inspected=1)
    assert wworld.run(partial_republish_pages=every).get("published") == 1
    (first,) = stager.valid()
    head = wworld.head()
    # Growing, but fewer than K more pages inspected: nothing is published.
    for inspected in (2, 3, 5):
        stager.stage(
            stager.full, gaps=(f"pages {inspected + 1}-{total}: pending",), inspected=inspected
        )
        counts = wworld.run(partial_republish_pages=every)
        assert counts.get("item_republish_throttled") == stager.shared, counts
        assert "published" not in counts and "item_built" not in counts, counts
        assert stager.valid() == [first] and wworld.head() == head
    # K pages more than the published object: replaced (strictly more complete).
    stager.stage(stager.full, gaps=(f"pages 7-{total}: pending",), inspected=6)
    assert wworld.run(partial_republish_pages=every).get("published") == 1
    (grown,) = stager.valid()
    assert grown != first
    # Completion: published whatever K, and it supersedes.
    stager.stage(stager.full, coverage="complete_for_profile", inspected=total, extra=True)
    counts = wworld.run(partial_republish_pages=10_000)
    assert counts.get("published") == 1, counts
    (complete,) = stager.valid()
    assert complete not in (first, grown)
    status = wworld.writer().status(PRINCIPAL, wworld.project_id)
    projects = status["projects"]
    assert isinstance(projects, list)
    assert (projects[0]["resumable_documents"], projects[0]["pending_pages"]) == (0, 0)


def test_writer_status_counts_resumable_documents_and_pending_pages(wworld: WWorld) -> None:
    """Counted per extracted document (its bytes), as the extraction status counts them.

    WP-PDI-20b: the `shared` items bound to the same bytes are one document.
    """
    stager = Restager(wworld)
    stager.stage(stager.full - 1, gaps=("pages 3-9: pending",), inspected=2)
    jobs = project_document_extraction_jobs
    with wworld.engine.begin() as connection:
        connection.execute(
            update(jobs).where(*stager._key(jobs)).values(status="partial", reason="pages_pending")
        )
    projects = wworld.writer().status(PRINCIPAL, wworld.project_id)["projects"]
    assert isinstance(projects, list)
    assert stager.shared > 1
    assert (projects[0]["resumable_documents"], projects[0]["pending_pages"]) == (1, 7)


# --- WP-PDI-21: new bytes under the same source version are set aside ---------------------

SAME_VERSION = "source_bytes_changed_same_version"
SET_ASIDE = f"item_set_aside_{SAME_VERSION}"


def _status(wworld: WWorld) -> dict[str, Any]:
    """The writer status of the one claimed project."""
    projects = wworld.writer().status(PRINCIPAL)["projects"]
    assert isinstance(projects, list) and len(projects) == 1
    return dict(projects[0])


def _sha_of(wworld: WWorld, item: str) -> str:
    table = project_document_mirror_bindings
    with wworld.engine.connect() as connection:
        return str(
            connection.execute(select(table.c.sha256).where(table.c.item_id == item)).scalar_one()
        )


def _rewrite_in_place(wworld: WWorld, item: str, donor: str) -> str:
    """SharePoint rewrote `item` without a new eTag: the mirror now holds other bytes.

    A synthetic stand-in for the production Precon workbooks: the item's
    binding stays `verified` at the same eTag, over the bytes of `donor`
    (bytes that are already hashed and staged), so the current eTag carries a
    new SHA-256 while the catalog holds an object of the old one. Returns the
    new SHA-256.
    """
    new = _sha_of(wworld, donor)
    assert new != _sha_of(wworld, item)
    bindings, mirror = project_document_mirror_bindings, project_document_mirror_observations
    with wworld.engine.begin() as connection:
        path, version = connection.execute(
            select(bindings.c.mirror_path, bindings.c.local_version).where(
                bindings.c.item_id == item
            )
        ).one()
        connection.execute(update(bindings).where(bindings.c.item_id == item).values(sha256=new))
        connection.execute(
            update(mirror)
            .where(mirror.c.path == path, mirror.c.version == version)
            .values(sha256=new)
        )
    return new


def _new_etag(wworld: WWorld, item: str) -> str:
    """The item's next version: a new INDEX admitted, and its binding verified at the new eTag."""
    etags = {i.item_id: i.etag for i in EXTRACTION_TEAM_ITEMS}
    guid, version = etags[item].rsplit(",", 1)
    etag = f"{guid},{int(version) + 1}"
    wworld.c.x.world.admit(
        tuple(replace(i, etag=etag) if i.item_id == item else i for i in EXTRACTION_TEAM_ITEMS)
    )
    table = project_document_mirror_bindings
    with wworld.engine.begin() as connection:  # the mirror's receipt of the new version
        connection.execute(
            update(table).where(table.c.item_id == item).values(source_etag=etag, receipt_etag=etag)
        )
    return etag


def _set_aside_items(wworld: WWorld) -> dict[str, tuple[str, str | None, int]]:
    """`item -> (status, reason, failures)` of every build record set aside."""
    table = project_document_content_writer_items
    with wworld.engine.connect() as connection:
        rows = connection.execute(
            select(table.c.item_id, table.c.status, table.c.reason, table.c.failures).where(
                table.c.reason == SAME_VERSION
            )
        ).all()
    return {row.item_id: (row.status, row.reason, row.failures) for row in rows}


def _stored_shas(wworld: WWorld, item: str) -> set[str]:
    table = project_document_content_objects
    with wworld.engine.connect() as connection:
        return set(
            connection.execute(
                select(table.c.source_sha256).where(table.c.item_id == item)
            ).scalars()
        )


#: The synthetic workbook rewritten in place, and the staged bytes it is rewritten to.
REWRITTEN, DONOR = "X-1", "R-1"


def _published_one_then_rewrite(wworld: WWorld) -> tuple[str, str, str]:
    """The workbook published alone (its object stored), then rewritten in place.

    Every other item waits (its binding held out for the first pass), as the
    ~100 documents behind the production stall did. Returns the item, its old
    and its new SHA-256.
    """
    with content_writer_sessions(wworld.engine)() as session:
        staged = {c.item_id for c in session.candidates(PRINCIPAL, wworld.project_id)}
    assert {REWRITTEN, DONOR} <= staged
    others = sorted(staged - {REWRITTEN})
    for other in others:
        wworld.set_binding(other, "conflict")
    assert wworld.run().get("published") == 1
    assert wworld.items() == [REWRITTEN]
    for other in others:
        wworld.set_binding(other, "verified")
    old = _sha_of(wworld, REWRITTEN)
    new = _rewrite_in_place(wworld, REWRITTEN, DONOR)
    assert _stored_shas(wworld, REWRITTEN) == {old}
    return REWRITTEN, old, new


def test_new_bytes_under_the_same_version_are_set_aside_and_the_rest_publishes(
    wworld: WWorld,
) -> None:
    """WP-PDI-21: the production stall (two Precon workbooks) never blocks a generation."""
    item, old, new = _published_one_then_rewrite(wworld)
    first = wworld.head()
    counts = wworld.run()
    assert counts.get("published") == 1 and counts.get(SET_ASIDE) == 1, counts
    assert "source_version_conflict" not in counts
    head = wworld.head()
    assert head != first and wworld.pointer()["publication_id"] == head  # type: ignore[index]
    assert set(wworld.generations().values()) == {"admitted"}
    states = wworld.valid()
    # Every other item is now valid; the item's old object is withdrawn (its
    # binding no longer verifies those bytes) and no object of the new bytes exists.
    assert {i for i, s in states.values() if s == "valid"} == set(wworld.items()) - {item}
    assert dict(states.values())[item] == "invalidated"
    assert _stored_shas(wworld, item) == {old}
    assert _set_aside_items(wworld) == {item: ("failed", SAME_VERSION, 1)}
    state = _status(wworld)
    assert (state["failures"], state["failure_code"], state["next_attempt_at"]) == (0, None, None)
    assert state["items_set_aside"] == {SAME_VERSION: 1}
    assert state["items"][f"failed:{SAME_VERSION}"] == 1
    # Settled: the next pass sets it aside again without a write, a failure or a backoff.
    again = wworld.run()
    assert again == {SET_ASIDE: 1, "idle": 1}, again
    assert _set_aside_items(wworld) == {item: ("failed", SAME_VERSION, 1)}
    # A new eTag is a new source version: the item is eligible again and published.
    _new_etag(wworld, item)
    counts = wworld.run()
    assert counts.get("published") == 1 and SET_ASIDE not in counts, counts
    assert _stored_shas(wworld, item) == {old, new}
    assert dict(wworld.valid().values()).get(item) is not None
    valid_items = {i for i, s in wworld.valid().values() if s == "valid"}
    assert item in valid_items
    assert _set_aside_items(wworld) == {}
    state = _status(wworld)
    assert state["items_set_aside"] == {}
    assert set(wworld.generations().values()) == {"admitted"}


def test_a_dry_run_counts_a_set_aside_item_and_records_nothing(wworld: WWorld) -> None:
    item, _, _ = _published_one_then_rewrite(wworld)
    report = wworld.writer().run(PRINCIPAL, dry_run=True, project_id=wworld.project_id)
    assert report.counts[SET_ASIDE] == 1 and report.counts["would_publish"] == 1, report.counts
    assert _set_aside_items(wworld) == {}
    assert item not in {i for i, s in wworld.valid().values() if s == "invalidated"}


@pytest.mark.parametrize("trigger", ["operator_run_once", "backoff_due"])
def test_the_stalled_production_state_recovers_on_the_next_pass(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    """WP-PDI-21 recovery: refused generations, a committed-but-refused pointer, a backoff.

    The writer before WP-PDI-21 (no set-aside, forced here) committed a
    generation carrying the rewritten item; admission refused it
    `source_version_conflict`, and every later pass (other work arriving)
    abandoned it and committed the next, refused again. The first pass of the
    fixed writer abandons the committed one, sets the item aside and publishes
    the rest over the last admitted head.
    """
    import my_pa.application.project_document_content_writer as module

    item, _, _ = _published_one_then_rewrite(wworld)
    head = wworld.head()
    assert head is not None
    monkeypatch.setattr(module, "_same_version_conflict", lambda *args: False)
    counts = wworld.run()
    assert counts.get("source_version_conflict") == 1, counts
    first = wworld.pointer()["publication_id"]  # type: ignore[index]
    assert wworld.generations()[first] == "committed" and wworld.head() == head
    other = next(i for i in wworld.items() if i != item)
    wworld.set_binding(other, "conflict")  # other work arrives: a different generation
    counts = wworld.run()
    assert counts.get("head_abandoned") == 1, counts
    assert counts.get("source_version_conflict") == 1, counts
    stuck = wworld.pointer()["publication_id"]  # type: ignore[index]
    assert stuck != first
    assert wworld.generations()[first] == "refused"
    assert wworld.generations()[stuck] == "committed" and wworld.head() == head
    monkeypatch.undo()  # deploy
    writer = wworld.writer()
    state = _status(wworld)
    assert (state["failures"], state["failure_code"]) == (2, "source_version_conflict")
    due = state["next_attempt_at"]
    assert due is not None
    # The scheduled pass honours the backoff the stall left behind.
    assert dict(writer.run(PRINCIPAL).counts) == {"retry_wait": 1}
    dry = writer.run(PRINCIPAL, dry_run=True, project_id=wworld.project_id)
    assert dry.counts["would_abandon"] == 1 and dry.counts[SET_ASIDE] == 1, dry.counts
    (plan,) = dry.plan
    assert (plan["predecessor"], plan["abandoned"]) == (head, [stuck])
    if trigger == "operator_run_once":
        counts = dict(writer.run_exclusive(PRINCIPAL, wworld.project_id).counts)
    else:
        clock = wworld.c.x.world.clock
        clock.tick(int((due - clock.now).total_seconds()) + 1)
        counts = dict(writer.run(PRINCIPAL).counts)
    assert counts.get("recovery_source_version_conflict") == 1, counts
    assert counts.get("head_abandoned") == 1 and counts.get("published") == 1, counts
    assert counts.get(SET_ASIDE) == 1, counts
    new = wworld.head()
    assert new is not None and new == plan["publication_id"]
    assert new not in (head, first, stuck)
    pointer = wworld.pointer()
    assert pointer is not None
    assert (pointer["publication_id"], pointer["previous_publication_id"]) == (new, head)
    generations = wworld.generations()
    assert (generations[first], generations[stuck], generations[new]) == (
        "refused",
        "refused",
        "admitted",
    )
    # Everything else published; the other item's binding broke, so it waits.
    states = dict(wworld.valid().values())
    assert states[item] == "invalidated" and other not in states
    assert {i for i, s in states.items() if s == "valid"} == set(wworld.items()) - {item, other}
    state = _status(wworld)
    assert (state["failures"], state["failure_code"], state["next_attempt_at"]) == (0, None, None)
    assert state["items_set_aside"] == {SAME_VERSION: 1}
    again = wworld.run()
    assert again == {SET_ASIDE: 1, "idle": 1}, again


# --- WP-PDI-20d corrective 3: a held page's placeholder is never content -----------------


def test_a_held_pages_placeholder_is_never_published_as_a_passage(wworld: WWorld) -> None:
    """The placeholder marks the held page in the staged text only: the published
    object has no passage for it (never embedded, never cited), lists the page as a
    `pending` gap and stays partial."""
    import gzip

    stager = Restager(wworld)
    # The job lists the held page `pending` (`assemble`); corrective 4: the store
    # never reads its placeholder (`staged_text`).
    stager.stage(
        stager.full, gaps=("pages 900-901: pending", "pages 999: pending"), inspected=stager.full
    )
    passages, jobs = project_document_extraction_passages, project_document_extraction_jobs
    marker = "[page 999: not yet extracted]"
    with wworld.engine.begin() as connection:
        connection.execute(
            insert(passages),
            [
                {
                    **stager.rows[-1],
                    "ordinal": stager.full + 1,
                    "locator": "page 999",
                    "text": marker,
                    "char_count": len(marker),
                    "char_start": 0,
                    "extraction_method": "page_pending",
                    "coverage": "partial",
                    "truncated": False,
                    "ocr_confidence": None,
                }
            ],
        )
        connection.execute(update(jobs).where(*stager._key(jobs)).values(passages=stager.full + 1))
    with wworld.engine.connect() as connection:
        store = SqlProjectDocumentContentWriterStore(connection)
        read = [
            text
            for candidate in store.candidates(PRINCIPAL, wworld.project_id)
            for text in store.staged_text(PRINCIPAL, wworld.project_id, candidate) or ()
        ]
    assert read and all(t.extraction_method != "page_pending" for t in read)
    counts = wworld.run()
    assert counts.get("published") == 1, counts
    (key,) = stager.valid()
    (metadata_path,) = (wworld.root / "CONTENT").rglob(f"{key}/metadata.json")
    metadata = json.loads(metadata_path.read_text())
    assert metadata["coverage"] == "partial"
    assert "pages 999: pending" in metadata["gaps"]
    (stream,) = (wworld.root / "CONTENT").rglob(f"{key}/passages.jsonl.gz")
    records = [json.loads(line) for line in gzip.decompress(stream.read_bytes()).splitlines()]
    assert len(records) == stager.full
    assert all(r["extraction_method"] != "page_pending" for r in records)
    assert all(marker not in r["text"] for r in records)


# --- WP-PDI-20e corrective 1 ---------------------------------------------------------------


def test_a_growing_unit_document_is_throttled_and_counted_pending(wworld: WWorld) -> None:
    """`units N+: pending` is a pending gap: republished only K units on, counted pending."""
    stager = Restager(wworld)
    every = 5
    stager.stage(stager.full - 1, gaps=("units 3+: pending",), inspected=2)
    assert wworld.run(partial_republish_pages=every).get("published") == 1
    (first,) = stager.valid()
    stager.stage(stager.full, gaps=("units 5+: pending",), inspected=4)
    counts = wworld.run(partial_republish_pages=every)
    assert counts.get("item_republish_throttled") == stager.shared, counts
    assert stager.valid() == [first]
    jobs = project_document_extraction_jobs
    with wworld.engine.begin() as connection:
        connection.execute(
            update(jobs).where(*stager._key(jobs)).values(status="partial", reason="pages_pending")
        )
    state = _status(wworld)
    assert (state["resumable_documents"], state["pending_pages"]) == (1, 1)


def test_an_object_over_the_content_bounds_is_a_visible_item_failure(wworld: WWorld) -> None:
    """An object the consumer would refuse (`content_too_large`) is never published
    silently short: the item fails with that code, counted and in the status."""
    stager = Restager(wworld)
    assert stager.full >= 2
    # WP-PDI-20e corrective 2: the admission's bounds reach the writer as settings.
    counts = wworld.run(content_limits=ContentLimits(max_passage_rows=1))
    code = "contract_content_too_large"
    assert counts.get(f"item_failed_{code}", 0) >= 1, counts
    state = _status(wworld)
    assert state["items"].get(f"failed:{code}", 0) >= 1, state["items"]


def test_an_object_only_its_build_can_judge_is_refused_by_the_same_bounds(
    wworld: WWorld,
) -> None:
    """A bound the staged counts cannot show (the decompression ratio) is checked
    when the object is built, with the admission's bounds: refused the same way."""
    counts = wworld.run(content_limits=ContentLimits(max_ratio=1, ratio_floor_bytes=1))
    assert counts["item_failed_contract_content_too_large"] >= 1, counts
    assert "published" not in counts


def test_an_object_past_the_admission_bounds_is_refused_before_its_text_is_read(
    wworld: WWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WP-PDI-20e corrective 2: refused visibly at the writer, from the staged counts."""

    def never(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        raise AssertionError("the staged text was read")

    monkeypatch.setattr(SqlProjectDocumentContentWriterStore, "staged_text", never)
    counts = wworld.run(content_limits=ContentLimits(max_decompressed_bytes=10))
    refused = counts["item_failed_contract_content_too_large"]
    assert refused >= 1 and "published" not in counts
    with wworld.engine.connect() as connection:
        reasons = connection.execute(
            select(project_document_content_writer_items.c.reason).where(
                project_document_content_writer_items.c.status == "failed"
            )
        ).scalars()
        assert set(reasons) == {"contract_content_too_large"}
