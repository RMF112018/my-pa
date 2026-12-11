"""WP-PDI-2: native CONTENT admission and source-located evidence (PDI-PLAT-07/08).

Every publication here is SYNTHETIC (`tests.pdi_publication_samples`): invented
drives, items, eTags, source hashes and passage text. The rows of the brief's
section 13 CONTENT matrix are each named in a test's docstring.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, select

from my_pa.application.project_documents import AdmissionSettings
from my_pa.domain.project_documents.content import (
    HISTORICAL,
    SOURCE_PASSAGE_AS_CAPTURED,
    ContentLimits,
    ObjectStatus,
)
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence import project_documents as persistence
from my_pa.infrastructure.persistence.project_documents import (
    CheckpointCorruptError,
    SqlProjectDocumentStore,
)
from my_pa.infrastructure.persistence.tables import (
    project_document_admissions,
    project_document_content_chain,
    project_document_content_checkpoint_states,
    project_document_content_checkpoints,
    project_document_content_current,
    project_document_content_deltas,
    project_document_content_objects,
    project_document_content_observations,
    project_document_content_passages,
    project_document_content_states,
    project_document_content_withheld,
    project_document_heads,
    project_document_items,
)
from tests.database.test_project_documents import (
    BASE_ENRICHMENT,
    BASE_SHARED,
    BASE_TEAM,
    ENRICHMENT,
    INDEX,
    PRINCIPAL,
    Scene,
    _Clock,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import (
    ContentObject,
    Item,
    SyntheticProject,
    deterministic_gzip,
    invalidate_version,
    two_libraries,
)

pytestmark = pytest.mark.database

CONTENT: Final = PublicationKind.CONTENT
ALL: Final = (INDEX, ENRICHMENT, CONTENT)


# --- helpers ------------------------------------------------------------------------


@pytest.fixture
def scene(migrated_engine: Engine, tmp_path: Path) -> Iterator[Scene]:
    """The WP-PDI-1 scene (same construction), over a fresh synthetic project."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = SyntheticProject(workspace, _project(migrated_engine))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    yield Scene(
        migrated_engine,
        workspace,
        project,
        clock,
        store,
        _service(migrated_engine, store, clock),  # type: ignore[arg-type]
    )


def _base(scene: Scene) -> str:
    """The PDI-1 base INDEX and ENRICHMENT, pointed; returns the INDEX id."""
    idx = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-01T00:00:00Z"
    )
    enr = scene.project.enrichment(BASE_ENRICHMENT, dependency=idx, observed="2026-12-01T00:00:00Z")
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    return idx


def _first(scene: Scene) -> tuple[str, str, ContentObject, ContentObject]:
    """Base + one CONTENT generation upserting T-1 and T-2, admitted."""
    idx = _base(scene)
    t1 = scene.project.content_object(
        "Team", "T-1", "etag-1", (("page:1", "Synthetic spec text."), ("page:2", "More text."))
    )
    t2 = scene.project.content_object("Team", "T-2", "etag-2", (("sheet:A1", "Drawing note."),))
    c1 = scene.project.content([t1.upsert(), t2.upsert()], [t1, t2], index=idx)
    scene.project.point(CONTENT, c1)
    scene.register(enable=ALL)
    report = scene.settle()
    assert report["content_admitted"] == 1, report
    return idx, c1, t1, t2


def _advance(
    scene: Scene,
    rows: list[dict[str, object]],
    objects: list[ContentObject],
    *,
    index: str,
    predecessor: str,
) -> tuple[str, Counter[str]]:
    identifier = scene.project.content(rows, objects, index=index, predecessor=predecessor)
    scene.project.point(CONTENT, identifier, previous=predecessor)
    return identifier, scene.settle()


def _failure(scene: Scene) -> str | None:
    code: str | None = scene.state(CONTENT).failure_code
    return code


def _fails(scene: Scene, code: str) -> None:
    """A CONTENT unit that fails with `code` and stores nothing of CONTENT."""
    scene.register(enable=ALL)
    report = scene.settle()
    assert report["content_failed"] == 1, report
    assert _failure(scene) == code
    assert scene.head(CONTENT) is None
    assert scene.count(project_document_content_objects) == 0
    assert scene.count(project_document_content_chain) == 0


def _current_items(scene: Scene) -> set[tuple[str, str]]:
    rows = scene.rows(
        select(
            project_document_content_current.c.item_id,
            project_document_content_current.c.source_etag,
        ).where(project_document_content_current.c.project_id == scene.project_id)
    )
    return {(r.item_id, r.source_etag) for r in rows}


_CONTENT_TABLES: Final = (
    project_document_content_objects,
    project_document_content_passages,
    project_document_content_observations,
    project_document_content_deltas,
    project_document_content_chain,
    project_document_content_states,
    project_document_content_current,
)


def _counts(scene: Scene) -> dict[str, int]:
    return {table.name: scene.count(table) for table in _CONTENT_TABLES}


def _states(scene: Scene) -> dict[str, str]:
    rows = scene.rows(
        select(
            project_document_content_states.c.version_key,
            project_document_content_states.c.status,
        ).where(project_document_content_states.c.project_id == scene.project_id)
    )
    return {r.version_key: r.status for r in rows}


# --- admission and evidence (PLAT-07, PLAT-08) ------------------------------------------


def test_a_content_generation_is_admitted_with_source_located_passages(scene: Scene) -> None:
    """First admission: objects, passages, delta origin, current projection, labels."""
    idx, c1, t1, t2 = _first(scene)
    assert scene.head(CONTENT) == c1
    assert scene.head(INDEX) == idx
    assert scene.count(project_document_content_objects) == 2
    assert scene.count(project_document_content_passages) == 3
    assert scene.count(project_document_content_deltas) == 2
    assert _current_items(scene) == {("T-1", "etag-1"), ("T-2", "etag-2")}
    found = scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1")
    assert [(p.locator, p.text) for p in found] == [
        ("page:1", "Synthetic spec text."),
        ("page:2", "More text."),
    ]
    first = found[0]
    assert first.labels == (SOURCE_PASSAGE_AS_CAPTURED,)
    assert (first.drive_id, first.source_etag, first.version_key) == (
        "b!synthetic-team-drive",
        "etag-1",
        t1.version_key,
    )
    assert first.source_sha256 == t1.source_sha256
    assert first.content_publication_id == c1
    assert first.index_publication_id == idx
    assert first.selected_variant is True
    origin = scene.rows(
        select(project_document_content_deltas).where(
            project_document_content_deltas.c.project_id == scene.project_id
        )
    )
    assert {(r.row_no, r.operation, r.metadata_sha256, r.version_key) for r in origin} == {
        (1, "upsert", t1.metadata_sha256, t1.version_key),
        (2, "upsert", t2.metadata_sha256, t2.version_key),
    }
    status = scene.service.status(PRINCIPAL, scene.project_id)
    assert status.content is not None
    assert (
        status.content.head_publication_id,
        status.content.chain_depth,
        status.content.objects,
        status.content.objects_valid,
        status.content.current_items,
        status.content.current_passages,
        status.content.stale_objects,
    ) == (c1, 1, 2, 2, 2, 3, 0)
    assert status.content.coverage == {"complete_for_profile": 2}
    assert scene.state(CONTENT).readiness == "ready"


def test_re_admission_of_the_same_pointer_is_idempotent(scene: Scene) -> None:
    """Idempotent re-admission: nothing is stored twice."""
    _, c1, _, _ = _first(scene)
    before = _counts(scene)
    assert scene.run()["content_unchanged"] == 1
    # The same generation re-committed (a new pointer, the same publication) is
    # recognised as the active head: nothing is validated or stored again.
    scene.project.point(CONTENT, c1, committed="2026-12-09T00:00:00Z")
    assert scene.settle()["content_unchanged"] == 1
    assert _counts(scene) == before


def test_classification_observations_carry_their_labels_and_exact_passages(
    scene: Scene,
) -> None:
    """Structured observations: advisory roles; captured / inferred / unknown claims."""
    idx = _base(scene)
    text = "Concrete strength 5000 psi per synthetic spec."
    t1 = scene.project.content_object(
        "Team",
        "T-1",
        "etag-1",
        (("page:1", text),),
        classification={
            "classification_method": "content_llm",
            "confidence": "high",
            "primary_evidence": [{"locator": "page:1", "quote": "synthetic spec"}],
            "secondary_roles": [
                {"role": "Spec", "evidence": [{"locator": "page:1", "quote": "not a quote"}]}
            ],
            "observations": [
                {
                    "field": "strength",
                    "value": "5000 psi",
                    "status": "observed",
                    "evidence": [{"locator": "page:1", "quote": "5000 psi"}],
                },
                {"field": "vendor", "value": "unknown", "status": "unknown", "evidence": []},
                {
                    "field": "csi",
                    "value": "03 30 00",
                    "status": "inferred",
                    "evidence": [{"locator": "page:1", "quote": "Concrete"}],
                },
            ],
        },
    )
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    scene.register(enable=ALL)
    assert scene.settle()["content_admitted"] == 1
    rows = scene.rows(
        select(project_document_content_observations).where(
            project_document_content_observations.c.project_id == scene.project_id
        )
    )
    claims = {
        (r.kind, r.field, r.evidence_label, r.locator, r.passage_ordinal, r.quote_in_passage)
        for r in rows
    }
    assert claims == {
        ("primary_role", "primary_role", "advisory", "page:1", 1, True),
        ("secondary_role", "secondary_role", "advisory", "page:1", 1, False),
        ("observation", "strength", "captured", "page:1", 1, True),
        ("observation", "vendor", "unknown", None, None, None),
        ("observation", "csi", "inferred", "page:1", 1, True),
    }
    assert not {r.evidence_label for r in rows} & {"derived", "live_source_verified"}


def test_a_claim_citing_a_locator_that_is_not_a_passage_is_refused(scene: Scene) -> None:
    idx = _base(scene)
    t1 = scene.project.content_object(
        "Team",
        "T-1",
        "etag-1",
        classification={
            "observations": [
                {
                    "field": "f",
                    "value": "v",
                    "status": "observed",
                    "evidence": [{"locator": "page:99", "quote": "x"}],
                }
            ]
        },
    )
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, "evidence_unlocated")


# --- the section 13 refusal matrix -------------------------------------------------------


def test_wrong_project_metadata_is_refused(scene: Scene) -> None:
    """Wrong project."""
    idx = _base(scene)
    t1 = scene.project.content_object(
        "Team", "T-1", "etag-1", metadata_override={"my_pa_project_id": "prj_someoneelse0001"}
    )
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, "identity_mismatch")


@pytest.mark.parametrize(
    "path",
    ["CONTENT/LIBRARIES/Team/../../../etc/metadata.json", "/abs/metadata.json"],
)
def test_unsafe_delta_references_are_refused(scene: Scene, path: str) -> None:
    """Unsafe references: traversal and absolute paths in a delta row."""
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    row = {**t1.upsert(), "metadata_path": path}
    scene.project.point(CONTENT, scene.project.content([row], [t1], index=idx))
    _fails(scene, "artifact_unsafe")


def test_an_unsafe_envelope_artifact_path_is_refused(scene: Scene) -> None:
    """Unsafe references: an envelope artifact outside its object folder."""
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    extra = {
        "name": "LIBRARIES/Team/T-1/" + t1.version_key + "/classification.json",
        "path": "CONTENT/../registry.json",
        "bytes": 1,
        "sha256": "0" * 64,
        "rows": None,
    }
    scene.project.point(
        CONTENT, scene.project.content([t1.upsert()], [t1], index=idx, extra_artifacts=[extra])
    )
    _fails(scene, "artifact_unsafe")


def test_a_symlinked_object_payload_is_refused(scene: Scene, tmp_path: Path) -> None:
    """Unsafe references: a symlink in place of a payload is never followed."""
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    target = scene.project.root / "CONTENT" / t1.directory / "passages.jsonl.gz"
    outside = tmp_path / "outside.gz"
    outside.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(outside)
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    scene.register(enable=ALL)
    assert scene.settle()["content_failed"] == 1
    assert _failure(scene) in {"artifact_unsafe", "artifact_unreadable", "artifact_absent"}
    assert scene.head(CONTENT) is None
    assert scene.count(project_document_content_objects) == 0


def test_an_unknown_capture_index_dependency_is_refused(scene: Scene) -> None:
    """Unknown dependency."""
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    c1 = scene.project.content([t1.upsert()], [t1], index=idx)
    # Re-point the envelope at an INDEX that was never published: same rows, new id.
    scene.project.index_facts["idx_" + "a" * 64] = scene.project.index_facts[idx]
    ghost = scene.project.content([t1.upsert()], [t1], index="idx_" + "a" * 64)
    assert ghost != c1
    scene.project.point(CONTENT, ghost)
    _fails(scene, "dependency_artifact_absent")


def test_a_fork_from_an_admitted_generation_is_refused_and_the_head_kept(scene: Scene) -> None:
    """Fork: a second successor of an already-applied generation."""
    idx, c1, t1, t2 = _first(scene)
    c2a, report = _advance(scene, [t1.invalidate()], [], index=idx, predecessor=c1)
    assert report["content_admitted"] == 1
    c2b = scene.project.content([t2.invalidate()], [], index=idx, predecessor=c1)
    scene.project.point(CONTENT, c2b, previous=c1)
    assert scene.settle()["content_failed"] == 1
    assert _failure(scene) == "chain_fork"
    assert scene.head(CONTENT) == c2a


def test_a_new_root_while_a_head_exists_is_a_fork(scene: Scene) -> None:
    idx, c1, t1, _ = _first(scene)
    root = scene.project.content([t1.invalidate("again")], [], index=idx)
    scene.project.point(CONTENT, root)
    assert scene.settle()["content_failed"] == 1
    assert _failure(scene) == "chain_fork"
    assert scene.head(CONTENT) == c1


def test_a_gap_in_the_predecessor_chain_is_refused(scene: Scene) -> None:
    """Gap: a predecessor that was never published."""
    idx, c1, t1, _ = _first(scene)
    missing = scene.project.content([t1.invalidate("m")], [], index=idx, predecessor=c1)
    after = scene.project.content([t1.upsert()], [], index=idx, predecessor=missing)
    shutil.rmtree(scene.project.generation_dir(CONTENT, missing))
    scene.project.point(CONTENT, after, previous=missing)
    assert scene.settle()["content_failed"] == 1
    assert _failure(scene) == "chain_gap"
    assert scene.head(CONTENT) == c1


def test_an_over_deep_chain_walk_is_bounded(scene: Scene) -> None:
    """Bounded traversal: more unadmitted generations than the limit is refused."""
    scene.service = _service(
        scene.engine,
        scene.store,  # type: ignore[arg-type]
        scene.clock,
        AdmissionSettings(retry_base_seconds=900, content=ContentLimits(max_chain_depth=2)),
    )
    idx, c1, t1, _ = _first(scene)
    _generations(scene, t1, idx, c1, 3)
    assert scene.settle()["content_failed"] == 1
    assert _failure(scene) == "chain_too_deep"
    assert scene.head(CONTENT) == c1


def _generations(scene: Scene, t1: ContentObject, idx: str, after: str, count: int) -> list[str]:
    """`count` pending generations after `after`, alternating invalidate / upsert of T-1."""
    made: list[str] = []
    previous = after
    for n in range(count):
        rows = [t1.invalidate(f"redo-{n}")] if n % 2 == 0 else [t1.upsert()]
        previous = scene.project.content(rows, [], index=idx, predecessor=previous)
        made.append(previous)
    scene.project.point(CONTENT, made[-1], previous=made[-2] if count > 1 else after)
    return made


def _content_admission(scene: Scene, publication: str) -> Any:  # noqa: ANN401
    return scene.rows(
        select(project_document_admissions).where(
            project_document_admissions.c.project_id == scene.project_id,
            project_document_admissions.c.publication_id == publication,
        )
    )[0]


def test_a_long_pending_chain_converges_over_passes(scene: Scene) -> None:
    """70 pending generations: the oldest 16 per pass, each a valid head, then the pointer."""
    idx, c1, t1, _ = _first(scene)
    made = _generations(scene, t1, idx, c1, 70)
    assert scene.run()["content_skipped_unstable"] == 1
    heads: list[str | None] = []
    outcomes: list[str] = []
    for _ in range(6):
        report = scene.run()
        outcomes += [k for k in report if k.startswith("content_")]
        heads.append(scene.head(CONTENT))
    assert outcomes == ["content_advanced"] * 4 + ["content_admitted", "content_unchanged"]
    assert heads[:5] == [made[15], made[31], made[47], made[63], made[69]]
    assert scene.count(project_document_content_chain) == 71
    # A prefix head records no pointer; the pointer's own generation does.
    assert _content_admission(scene, made[15]).pointer_version is None
    assert _content_admission(scene, made[69]).pointer_version is not None
    assert _content_admission(scene, made[69]).state == "active"
    assert scene.state(CONTENT).failure_code is None
    assert _current_items(scene) == {("T-1", "etag-1"), ("T-2", "etag-2")}


def _big_object(scene: Scene, item: str, etag: str) -> ContentObject:
    """An object whose passages stay large compressed (hex of a hash chain)."""
    seed = hashlib.sha256(item.encode())
    chunks = []
    for n in range(24):
        text = ""
        while len(text) < 8000:
            seed = hashlib.sha256(seed.digest())
            text += seed.hexdigest()
        chunks.append((f"page:{n + 1}", text))
    return scene.project.content_object("Team", item, etag, tuple(chunks))


def test_the_unit_byte_budget_admits_a_prefix_per_pass(scene: Scene) -> None:
    """A chain over the byte budget converges: one generation that fits per pass."""
    idx, c1, _, _ = _first(scene)
    t3 = _big_object(scene, "T-3", "etag-3")
    same = _big_object(scene, "SAME", "etag-team-same")
    size = max(sum(f[0] for f in o.files.values()) for o in (t3, same))
    c2 = scene.project.content([t3.upsert()], [t3], index=idx, predecessor=c1)
    c3 = scene.project.content([same.upsert()], [same], index=idx, predecessor=c2)
    scene.project.point(CONTENT, c3, previous=c2)
    scene.service = _service(
        scene.engine,
        scene.store,  # type: ignore[arg-type]
        scene.clock,
        AdmissionSettings(retry_base_seconds=900, max_unit_bytes=size * 3 // 2),
    )
    scene.run()
    assert scene.run()["content_advanced"] == 1
    assert scene.head(CONTENT) == c2
    assert scene.run()["content_admitted"] == 1
    assert scene.head(CONTENT) == c3


def test_one_generation_over_the_budget_is_refused_and_backs_off(scene: Scene) -> None:
    """Alone over budget: a closed refusal, recorded on this pointer version; no loop."""
    idx, c1, _, _ = _first(scene)
    t3 = _big_object(scene, "T-3", "etag-3")
    size = sum(f[0] for f in t3.files.values())
    c2 = scene.project.content([t3.upsert()], [t3], index=idx, predecessor=c1)
    scene.project.point(CONTENT, c2, previous=c1)
    scene.service = _service(
        scene.engine,
        scene.store,  # type: ignore[arg-type]
        scene.clock,
        AdmissionSettings(retry_base_seconds=3600, max_unit_bytes=size // 2),
    )
    scene.run()
    assert scene.run()["content_failed"] == 1
    assert _failure(scene) == "publication_too_large"
    assert scene.run()["content_retry_wait"] == 1
    assert scene.head(CONTENT) == c1


def test_a_pointer_naming_the_wrong_predecessor_is_refused(scene: Scene) -> None:
    idx, c1, t1, _ = _first(scene)
    c2 = scene.project.content([t1.invalidate("redo")], [], index=idx, predecessor=c1)
    scene.project.point(CONTENT, c2)
    assert scene.settle()["content_failed"] == 1
    assert _failure(scene) == "pointer_predecessor_mismatch"
    assert scene.head(CONTENT) == c1


def test_an_object_outside_the_envelope_libraries_is_refused(scene: Scene) -> None:
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    s1 = scene.project.content_object("Shared", "S-1", "etag-s1")
    scene.project.point(
        CONTENT, scene.project.content([t1.upsert()], [t1, s1], index=idx, libraries=["Team"])
    )
    _fails(scene, "library_scope_mismatch")


def test_a_multi_generation_chain_is_applied_in_order_in_one_pass(scene: Scene) -> None:
    """Linear predecessor chain: intermediates applied in order, recorded historical."""
    idx, c1, t1, _ = _first(scene)
    c2 = scene.project.content([t1.invalidate("redo")], [], index=idx, predecessor=c1)
    c3 = scene.project.content([t1.upsert()], [], index=idx, predecessor=c2)
    scene.project.point(CONTENT, c3, previous=c2)
    assert scene.settle()["content_admitted"] == 1
    assert scene.head(CONTENT) == c3
    chain = scene.rows(
        select(
            project_document_content_chain.c.position,
            project_document_content_chain.c.publication_id,
        )
        .where(project_document_content_chain.c.project_id == scene.project_id)
        .order_by(project_document_content_chain.c.position)
    )
    assert [r.publication_id for r in chain] == [c1, c2, c3]
    states = dict(
        scene.rows(
            select(
                project_document_admissions.c.publication_id,
                project_document_admissions.c.state,
            ).where(
                project_document_admissions.c.project_id == scene.project_id,
                project_document_admissions.c.kind == "content",
            )
        )
    )
    assert states == {c1: "historical", c2: "historical", c3: "active"}
    assert _states(scene)[t1.version_key] == "valid"


@pytest.mark.parametrize(
    ("stream", "code"),
    [
        (b"not a gzip stream at all", "gzip_invalid"),
        (deterministic_gzip(b"x")[:-4], "gzip_invalid"),
        (deterministic_gzip(b"{}\n") + b"trailing", "gzip_invalid"),
        (deterministic_gzip(b"\0" * (4 * 1024 * 1024)), "content_too_large"),
    ],
    ids=["malformed", "truncated", "trailing", "zip-bomb"],
)
def test_bad_or_bomb_shaped_gzip_is_refused(scene: Scene, stream: bytes, code: str) -> None:
    """Malformed, over-limit and zip-bomb gzip."""
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1", passages_bytes=stream)
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, code)


def test_an_over_limit_decompressed_size_is_refused(scene: Scene) -> None:
    """Over-limit: the byte ceiling, independent of the ratio."""
    scene.service = _service(
        scene.engine,
        scene.store,  # type: ignore[arg-type]
        scene.clock,
        AdmissionSettings(retry_base_seconds=900, content=ContentLimits(max_decompressed_bytes=64)),
    )
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1", (("p", "y" * 200),))
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, "content_too_large")


def test_duplicate_locators_are_refused(scene: Scene) -> None:
    """Duplicate locators."""
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1", (("p", "a"), ("p", "b")))
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, "duplicate_locator")


def test_an_over_long_locator_is_refused_before_the_database(scene: Scene) -> None:
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1", (("p" * 301, "a"),))
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, "field_too_long")


def test_conflicting_source_hashes_for_one_source_version_are_refused(scene: Scene) -> None:
    """Conflicting source versions: one exact eTag, two source SHA-256 values."""
    idx = _base(scene)
    a = scene.project.content_object("Team", "T-1", "etag-1")
    b = scene.project.content_object(
        "Team", "T-1", "etag-1", source_sha256="b" * 64, profile="other-profile"
    )
    scene.project.point(CONTENT, scene.project.content([a.upsert(), b.upsert()], [a, b], index=idx))
    _fails(scene, "source_version_conflict")


def test_a_conflict_with_a_stored_object_is_refused(scene: Scene) -> None:
    idx, c1, _, _ = _first(scene)
    b = scene.project.content_object(
        "Team", "T-1", "etag-1", source_sha256="c" * 64, profile="other-profile"
    )
    _, report = _advance(scene, [b.upsert()], [b], index=idx, predecessor=c1)
    assert report["content_failed"] == 1
    assert _failure(scene) == "source_version_conflict"
    assert scene.head(CONTENT) == c1


def test_a_republished_object_must_be_the_stored_object_byte_for_byte(scene: Scene) -> None:
    """Same version key, different metadata bytes (outside the key): refused, not ignored."""
    idx, c1, _, _ = _first(scene)
    t1b = scene.project.content_object(
        "Team",
        "T-1",
        "etag-1",
        (("page:1", "Synthetic spec text."), ("page:2", "More text.")),
        metadata_override={"gaps": ["a gap the stored object does not have"]},
    )
    _, report = _advance(scene, [t1b.upsert()], [t1b], index=idx, predecessor=c1)
    assert report["content_failed"] == 1
    assert _failure(scene) == "object_mismatch"
    assert scene.head(CONTENT) == c1


def test_an_object_for_a_source_version_the_index_never_saw_is_refused(scene: Scene) -> None:
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-never")
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    _fails(scene, "source_version_unknown")


def _mutate_metadata(obj: ContentObject, scene: Scene, **fields: object) -> None:
    path = scene.project.root / "CONTENT" / obj.directory / "metadata.json"
    document = json.loads(path.read_bytes())
    document.update(fields)
    path.write_bytes(json.dumps(document).encode())


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda o, s: _corrupt(o, s, "passages.jsonl.gz"), "artifact_corrupt"),
        (lambda o, s: _truncate(o, s, "passages.jsonl.gz"), "artifact_corrupt"),
        (None, "payload_mismatch"),
        ("version_key", "version_key_mismatch"),
        ("row_sha", "object_mismatch"),
    ],
    ids=["payload-hash", "payload-length", "payload-binding", "version-key", "row-binding"],
)
def test_hash_and_length_mismatches_are_refused(
    scene: Scene, mutate: Callable[[ContentObject, Scene], None] | str | None, code: str
) -> None:
    """Hash and length mismatches."""
    idx = _base(scene)
    override: dict[str, object] = {}
    if mutate is None:
        override = {"payload_sha256": "d" * 64}
    elif mutate == "version_key":
        override = {"version_key": "v_" + "e" * 64}
    t1 = scene.project.content_object("Team", "T-1", "etag-1", metadata_override=override)
    row = t1.upsert()
    if mutate == "row_sha":
        row["metadata_sha256"] = "f" * 64
    c1 = scene.project.content([row], [t1], index=idx)
    if callable(mutate):
        mutate(t1, scene)
    scene.project.point(CONTENT, c1)
    _fails(scene, code)


def _corrupt(obj: ContentObject, scene: Scene, name: str) -> None:
    path = scene.project.root / "CONTENT" / obj.directory / name
    data = bytearray(path.read_bytes())
    data[-1] ^= 0xFF
    path.write_bytes(bytes(data))


def _truncate(obj: ContentObject, scene: Scene, name: str) -> None:
    path = scene.project.root / "CONTENT" / obj.directory / name
    path.write_bytes(path.read_bytes()[:-1])


def test_an_object_no_row_upserts_is_unreferenced(scene: Scene) -> None:
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    t2 = scene.project.content_object("Team", "T-2", "etag-2")
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1, t2], index=idx))
    _fails(scene, "artifact_unreferenced")


def test_a_row_naming_an_object_nobody_published_is_unknown(scene: Scene) -> None:
    idx = _base(scene)
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [], index=idx))
    _fails(scene, "object_unknown")


# --- delta semantics ------------------------------------------------------------------


def test_upsert_then_invalidate_then_upsert_follows_the_latest_row(scene: Scene) -> None:
    """Upsert and invalidate; exact origin preserved; historical labelling."""
    idx, c1, t1, _ = _first(scene)
    c2, report = _advance(scene, [t1.invalidate("re-extracted")], [], index=idx, predecessor=c1)
    assert report["content_admitted"] == 1
    assert _current_items(scene) == {("T-2", "etag-2")}
    state = scene.rows(
        select(project_document_content_states).where(
            project_document_content_states.c.version_key == t1.version_key
        )
    )[0]
    assert (state.status, state.reason, state.row_no) == ("invalidated", "re-extracted", 1)
    assert scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1") == []
    # Ruling (corrective cycle 1): a producer-invalidated object is not history.
    assert scene.service.historical_passages(PRINCIPAL, scene.project_id, t1.version_key) == []
    _, report = _advance(scene, [t1.upsert()], [], index=idx, predecessor=c2)
    assert report["content_admitted"] == 1
    assert _current_items(scene) == {("T-1", "etag-1"), ("T-2", "etag-2")}
    history = scene.service.historical_passages(PRINCIPAL, scene.project_id, t1.version_key)
    assert [p.locator for p in history] == ["page:1", "page:2"]
    assert all(p.labels == (SOURCE_PASSAGE_AS_CAPTURED, HISTORICAL) for p in history)


@pytest.mark.parametrize(
    ("reason", "withholding", "presence"),
    [
        ("access_revoked: sharing removed", "access_revoked", "access_revoked"),
        ("out-of-scope", "out_of_scope", "out_of_scope"),
        ("removed", "removed", "current"),
    ],
)
def test_a_withholding_invalidation_is_sticky_for_current_and_history(
    scene: Scene, reason: str, withholding: str, presence: str
) -> None:
    """A producer invalidation whose reason withholds the item excludes it everywhere."""
    idx, c1, t1, _ = _first(scene)
    c2, report = _advance(scene, [t1.invalidate(reason)], [], index=idx, predecessor=c1)
    assert report["content_admitted"] == 1
    withheld = scene.rows(
        select(project_document_content_withheld).where(
            project_document_content_withheld.c.project_id == scene.project_id
        )
    )
    assert [(w.item_id, w.withholding, w.row_no) for w in withheld] == [("T-1", withholding, 1)]
    item = scene.rows(
        select(project_document_items.c.presence).where(
            project_document_items.c.project_id == scene.project_id,
            project_document_items.c.item_id == "T-1",
        )
    )
    assert {r.presence for r in item} == {presence}
    # Re-upserting the same object does not bring the item back.
    _, report = _advance(scene, [t1.upsert()], [], index=idx, predecessor=c2)
    assert report["content_admitted"] == 1
    assert _current_items(scene) == {("T-2", "etag-2")}
    assert scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1") == []
    assert scene.service.historical_passages(PRINCIPAL, scene.project_id, t1.version_key) == []


def test_an_ordinary_invalidation_reason_withholds_nothing(scene: Scene) -> None:
    idx, c1, t1, _ = _first(scene)
    _advance(scene, [t1.invalidate("re-extracted")], [], index=idx, predecessor=c1)
    assert scene.count(project_document_content_withheld) == 0


def test_disabling_content_withdraws_the_projection_and_enabling_restores_it(
    scene: Scene,
) -> None:
    _first(scene)
    before = _current_items(scene)
    assert before
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=False)
    assert _current_items(scene) == set()
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentStore(connection)
        assert store.current_passages(PRINCIPAL, scene.project_id) == []
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=True)
    assert _current_items(scene) == before
    assert scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1")


def test_an_upsert_and_an_invalidation_in_one_delta_apply_in_order(scene: Scene) -> None:
    idx, c1, t1, _ = _first(scene)
    _, report = _advance(scene, [t1.upsert(), t1.invalidate("redo")], [], index=idx, predecessor=c1)
    assert report["content_admitted"] == 1
    assert _current_items(scene) == {("T-2", "etag-2")}


def test_a_whole_source_version_invalidation_reaches_every_variant(scene: Scene) -> None:
    idx, c1, t1, _ = _first(scene)
    variant = scene.project.content_object(
        "Team", "T-1", "etag-1", profile="ocr", coverage="partial"
    )
    c2, _ = _advance(scene, [variant.upsert()], [variant], index=idx, predecessor=c1)
    _advance(
        scene,
        [invalidate_version("Team", "T-1", "etag-1", "source withdrawn")],
        [],
        index=idx,
        predecessor=c2,
    )
    states = _states(scene)
    assert states[t1.version_key] == states[variant.version_key] == "invalidated"
    assert _current_items(scene) == {("T-2", "etag-2")}


def test_a_missing_row_is_not_a_deletion(scene: Scene) -> None:
    """A missing row is not a deletion."""
    idx, c1, _, _ = _first(scene)
    t3 = scene.project.content_object("Team", "T-3", "etag-3")
    _advance(scene, [t3.upsert()], [t3], index=idx, predecessor=c1)
    assert _current_items(scene) == {("T-1", "etag-1"), ("T-2", "etag-2"), ("T-3", "etag-3")}
    assert set(_states(scene).values()) == {"valid"}


def test_only_the_objects_a_delta_names_are_touched(scene: Scene) -> None:
    """Bounded deltas: untouched objects keep their original record."""
    idx, c1, t1, t2 = _first(scene)
    _advance(scene, [t1.invalidate("x")], [], index=idx, predecessor=c1)
    rows = {
        r.version_key: r.admission_id
        for r in scene.rows(select(project_document_content_states))
        if r.project_id == scene.project_id
    }
    first = scene.rows(
        select(project_document_admissions.c.admission_id).where(
            project_document_admissions.c.publication_id == c1
        )
    )[0][0]
    assert rows[t2.version_key] == first
    assert rows[t1.version_key] != first


# --- current eligibility ----------------------------------------------------------------


def test_an_index_advance_invalidates_stale_content_in_the_same_pass(scene: Scene) -> None:
    """INDEX advancing invalidates stale content in the same pass."""
    _, c1, _, _ = _first(scene)
    team = tuple(
        Item(i.item_id, i.path, "etag-1b", kind=i.kind) if i.item_id == "T-1" else i
        for i in BASE_TEAM
    )
    newer = scene.project.index(two_libraries(team, BASE_SHARED), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    report = scene.settle()
    assert report["index_admitted"] == 1
    assert scene.head(INDEX) == newer
    assert _current_items(scene) == {("T-2", "etag-2")}
    assert scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1") == []
    content = scene.service.status(PRINCIPAL, scene.project_id).content
    assert content is not None
    assert content.stale_objects == 1
    assert scene.head(CONTENT) == c1


def test_the_passage_query_guards_independently_of_the_projection(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Query-time guard: a stale projection row still cannot be served."""
    _first(scene)
    monkeypatch.setattr(SqlProjectDocumentStore, "_rebuild_content_current", lambda *a, **k: None)
    team = tuple(
        Item(i.item_id, i.path, "etag-1b", kind=i.kind) if i.item_id == "T-1" else i
        for i in BASE_TEAM
    )
    newer = scene.project.index(two_libraries(team, BASE_SHARED), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    assert ("T-1", "etag-1") in _current_items(scene)  # the projection was left stale
    assert scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1") == []


@pytest.mark.parametrize("guard", ["withheld", "disabled"])
def test_the_passage_query_guards_withholding_and_the_switch_without_the_projection(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    """Query-time guard: a producer withholding or a disabled kind serves nothing."""
    _, c1, t1, _ = _first(scene)
    monkeypatch.setattr(SqlProjectDocumentStore, "_rebuild_content_current", lambda *a, **k: None)
    with scene.engine.begin() as connection:
        if guard == "withheld":
            row_no = 1
            connection.execute(
                project_document_content_withheld.insert().values(
                    principal_id=PRINCIPAL,
                    project_id=scene.project_id,
                    drive_id=t1.drive_id,
                    item_id="T-1",
                    withholding="removed",
                    admission_id=_content_admission(scene, c1).admission_id,
                    row_no=row_no,
                    withheld_at=scene.clock(),
                )
            )
        else:
            SqlProjectDocumentStore(connection).set_enabled(
                PRINCIPAL, scene.project_id, CONTENT, False, scene.clock()
            )
    assert ("T-1", "etag-1") in _current_items(scene)  # the projection was left stale
    with scene.engine.begin() as connection:
        found = SqlProjectDocumentStore(connection).current_passages(
            PRINCIPAL, scene.project_id, item_id="T-1"
        )
    assert found == []


def test_withholding_an_item_removes_current_and_historical_evidence(scene: Scene) -> None:
    """Revocation and removal exclusion (sticky)."""
    idx, c1, t1, _ = _first(scene)
    scene.service.withhold(
        PRINCIPAL, scene.project_id, "b!synthetic-team-drive", "T-1", "access_revoked"
    )
    assert _current_items(scene) == {("T-2", "etag-2")}
    assert scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1") == []
    assert scene.service.historical_passages(PRINCIPAL, scene.project_id, t1.version_key) == []
    # A later observation of the same item does not restore it.
    again = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-06T00:00:00Z"
    )
    scene.project.point(INDEX, again)
    scene.settle()
    _advance(scene, [t1.upsert()], [], index=idx, predecessor=c1)
    assert ("T-1", "etag-1") not in _current_items(scene)


def test_an_item_removed_from_the_index_leaves_current_content(scene: Scene) -> None:
    _first(scene)
    team = tuple(i for i in BASE_TEAM if i.item_id != "T-2")
    newer = scene.project.index(two_libraries(team, BASE_SHARED), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    assert _current_items(scene) == {("T-1", "etag-1")}


def test_variants_coexist_and_one_is_selected_deterministically(scene: Scene) -> None:
    """Variant coexistence with deterministic selection."""
    idx = _base(scene)
    partial = scene.project.content_object(
        "Team", "T-1", "etag-1", (("p", "ocr text"),), profile="ocr", coverage="partial"
    )
    complete = scene.project.content_object(
        "Team", "T-1", "etag-1", (("p", "layer text"),), profile="text-layer"
    )
    scene.project.point(
        CONTENT,
        scene.project.content(
            [partial.upsert(), complete.upsert()], [partial, complete], index=idx
        ),
    )
    scene.register(enable=ALL)
    assert scene.settle()["content_admitted"] == 1
    rows = scene.rows(
        select(
            project_document_content_current.c.version_key,
            project_document_content_current.c.variant_rank,
            project_document_content_current.c.selected,
        ).where(project_document_content_current.c.project_id == scene.project_id)
    )
    assert {(r.version_key, r.variant_rank, r.selected) for r in rows} == {
        (complete.version_key, 1, True),
        (partial.version_key, 2, False),
    }
    selected = scene.service.current_passages(PRINCIPAL, scene.project_id, item_id="T-1")
    assert [p.text for p in selected] == ["layer text"]
    both = scene.service.current_passages(
        PRINCIPAL, scene.project_id, item_id="T-1", selected_only=False
    )
    assert [(p.text, p.selected_variant) for p in both] == [
        ("layer text", True),
        ("ocr text", False),
    ]


# --- heads, history, recovery -------------------------------------------------------------


def test_an_older_pointer_is_history_only(scene: Scene) -> None:
    """The superseded / older pointer path."""
    idx, c1, t1, _ = _first(scene)
    c2, _ = _advance(scene, [t1.invalidate("x")], [], index=idx, predecessor=c1)
    scene.project.point(CONTENT, c1, committed="2026-12-04T00:00:00Z")
    report = scene.settle()
    assert report["content_superseded"] == 1
    assert scene.head(CONTENT) == c2
    assert scene.state(CONTENT).failure_code is None


def test_the_content_head_never_moves_index_or_enrichment(scene: Scene) -> None:
    """The content head never regresses INDEX or ENRICHMENT."""
    idx = _base(scene)
    scene.register(enable=(INDEX, ENRICHMENT))
    scene.settle()
    newer = scene.project.index(
        two_libraries(BASE_TEAM, BASE_SHARED), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    scene.settle()
    heads_before = {k: scene.head(k) for k in (INDEX, ENRICHMENT)}
    t1 = scene.project.content_object("Team", "T-1", "etag-1")
    # Captured against the older INDEX: admitted, but the INDEX head stays put.
    scene.project.point(CONTENT, scene.project.content([t1.upsert()], [t1], index=idx))
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=True)
    assert scene.settle()["content_admitted"] == 1
    assert {k: scene.head(k) for k in (INDEX, ENRICHMENT)} == heads_before
    assert heads_before[INDEX] == newer
    assert _current_items(scene) == {("T-1", "etag-1")}  # same eTag in the newer INDEX


def test_a_crash_mid_promotion_leaves_nothing(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash mid-promotion leaves nothing."""
    idx, c1, t1, _ = _first(scene)
    before = _counts(scene)

    def crash(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise RuntimeError("synthetic crash")

    t3 = scene.project.content_object("Team", "T-3", "etag-3")
    monkeypatch.setattr(SqlProjectDocumentStore, "_rebuild_content_current", crash)
    _, report = _advance(scene, [t3.upsert(), t1.invalidate("x")], [t3], index=idx, predecessor=c1)
    assert report["content_unit_failed"] == 1
    assert _failure(scene) == "internal_error"
    assert scene.head(CONTENT) == c1
    assert _counts(scene) == before
    assert _states(scene)[t1.version_key] == "valid"


def test_checkpoint_replay_equals_full_replay(scene: Scene) -> None:
    """Checkpoint vs full replay, and a corrupt checkpoint is refused."""
    idx, c1, t1, t2 = _first(scene)
    c2, _ = _advance(scene, [t1.invalidate("a")], [], index=idx, predecessor=c1)
    assert scene.service.checkpoint(PRINCIPAL, scene.project_id) is not None
    t3 = scene.project.content_object("Team", "T-3", "etag-3")
    c3, _ = _advance(scene, [t3.upsert(), t2.invalidate("b")], [t3], index=idx, predecessor=c2)
    _advance(
        scene,
        [t1.upsert(), invalidate_version("Team", "T-3", "etag-3", "c")],
        [],
        index=idx,
        predecessor=c3,
    )
    with scene.engine.begin() as connection:
        store = SqlProjectDocumentStore(connection)
        full = store.replay_content(PRINCIPAL, scene.project_id, from_checkpoint=False)
        partial = store.replay_content(PRINCIPAL, scene.project_id, from_checkpoint=True)
        incremental = store.content_state(PRINCIPAL, scene.project_id)
    assert full == partial == incremental
    assert {k: v.status for k, v in full.items()} == {
        t1.version_key: ObjectStatus.VALID,
        t2.version_key: ObjectStatus.INVALIDATED,
        t3.version_key: ObjectStatus.INVALIDATED,
    }
    assert scene.service.rebuild_content(PRINCIPAL, scene.project_id) == 3
    with scene.engine.begin() as connection:
        connection.execute(
            project_document_content_checkpoint_states.update()
            .where(project_document_content_checkpoint_states.c.project_id == scene.project_id)
            .values(reason="tampered")
        )
    with scene.engine.begin() as connection, pytest.raises(CheckpointCorruptError):
        SqlProjectDocumentStore(connection).replay_content(
            PRINCIPAL, scene.project_id, from_checkpoint=True
        )


def test_periodic_checkpoints_are_written_at_the_interval(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(persistence, "CHECKPOINT_INTERVAL", 2)
    idx, c1, t1, _ = _first(scene)
    c2 = scene.project.content([t1.invalidate("a")], [], index=idx, predecessor=c1)
    c3 = scene.project.content([t1.upsert()], [], index=idx, predecessor=c2)
    scene.project.point(CONTENT, c3, previous=c2)
    scene.settle()
    status = scene.service.status(PRINCIPAL, scene.project_id).content
    assert status is not None
    assert (status.chain_depth, status.checkpoint_depth) == (3, 2)


def test_an_operator_checkpoint_is_verified_against_a_full_replay(scene: Scene) -> None:
    """Checkpoint independence: a drifted incremental state is never snapshotted."""
    _first(scene)
    with scene.engine.begin() as connection:
        connection.execute(
            project_document_content_states.update()
            .where(project_document_content_states.c.project_id == scene.project_id)
            .values(reason="drifted")
        )
    with scene.engine.begin() as connection, pytest.raises(CheckpointCorruptError):
        SqlProjectDocumentStore(connection).checkpoint(PRINCIPAL, scene.project_id, scene.clock())
    assert scene.count(project_document_content_checkpoints) == 0


@pytest.mark.parametrize("every", [1, 4])
def test_every_kth_automatic_checkpoint_is_verified(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, every: int
) -> None:
    """Interval 1: position 2's automatic checkpoint is verified only when K divides 2."""
    monkeypatch.setattr(persistence, "CHECKPOINT_INTERVAL", 1)
    monkeypatch.setattr(persistence, "CHECKPOINT_VERIFY_EVERY", every)
    idx, c1, t1, t2 = _first(scene)
    with scene.engine.begin() as connection:
        connection.execute(
            project_document_content_states.update()
            .where(
                project_document_content_states.c.project_id == scene.project_id,
                project_document_content_states.c.version_key == t2.version_key,
            )
            .values(reason="drifted")
        )
    _, report = _advance(scene, [t1.invalidate("redo")], [], index=idx, predecessor=c1)
    if every == 1:
        assert report["content_unit_failed"] == 1
        assert scene.head(CONTENT) == c1
    else:
        assert report["content_admitted"] == 1


def test_content_is_partitioned_by_principal(scene: Scene, migrated_engine: Engine) -> None:
    _first(scene)
    with pytest.raises(Exception):  # noqa: B017 - the service refuses an unknown project
        scene.service.current_passages("prn_pdiadmissiontest02", scene.project_id)
    with migrated_engine.begin() as connection:
        store = SqlProjectDocumentStore(connection)
        assert store.current_passages("prn_pdiadmissiontest02", scene.project_id) == []
    assert scene.rows(
        select(project_document_heads.c.kind).where(
            project_document_heads.c.project_id == scene.project_id,
            project_document_heads.c.kind == "content",
        )
    )
