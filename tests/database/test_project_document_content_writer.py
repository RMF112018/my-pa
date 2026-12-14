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
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, func, select, update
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
)
from tests.database.test_project_document_classification import CWorld
from tests.database.test_project_document_classification import cworld as cworld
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
    # Found by the stat on the retry: refused again, never overwritten.
    counts = wworld.run()
    assert counts.get("object_conflict") == 1
    assert planted[0].read_bytes() == b"not ours\n"
    assert wworld.head() is None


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
