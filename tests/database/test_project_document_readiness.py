"""WP-PDI-7: production readiness of the native consumers (PDI-PLAT-17/18, section 13).

The `database` tier, on a disposable head-migrated clone, through the real
services, the real catalog stores and a real contained files workspace. It
closes the synthetic gaps of the section 13 test table that no earlier work
package covered whole:

* consumer health in `project_documents.status` (every consumer apart, with
  reasons, counts and last attempted/successful instants, partitioned);
* the retention dry run (default `preserve`, never a deletion) and its
  operator CLI, with checkpoint (compaction) and content rebuild (replay);
* durable restart: failure, backoff and the last good head survive a new
  service instance; an unchanged generation re-pointed is no duplicate;
* a pointer that advances after activation is reported stale while the last
  good head serves, then converges; a suspended kind keeps serving its head;
* cursors replayed against another project or tampered on every paged read.

Every name, id, eTag and passage here is SYNTHETIC.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, func, insert, select, update
from sqlalchemy.engine import make_url

from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError
from my_pa.application.project_document_reads import (
    ChangesRequest,
    ContentSearchRequest,
    ProjectDocumentReads,
    SearchRequest,
    StatusRequest,
)
from my_pa.bootstrap import project_documents as cli
from my_pa.bootstrap.gateway import local_principal
from my_pa.contracts.ports import FileWorkspaceUnavailableError
from my_pa.domain.project_documents.health import RetentionRefusedError
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    METADATA,
    project_document_admissions,
    project_document_classification_jobs,
    project_document_content_checkpoints,
    project_document_content_writer_states,
    project_document_extraction_jobs,
    project_document_observations,
)
from tests.database.test_project_document_classification import (  # noqa: F401
    CWorld,
    cworld,
    xworld,
)
from tests.database.test_project_document_reads import (
    ALL,
    CONTENT,
    INDEX,
    NOW,
    SHARED_ITEMS,
    TEAM_ITEMS,
    _call,
    _publish,
    _ready,
    _second_scene,
    _tamper,
)
from tests.database.test_project_documents import (
    OTHER,
    PRINCIPAL,
    T0,
    Scene,
    _Clock,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import SYNTHETIC_ROOT, Item, SyntheticProject, two_libraries

pytestmark = pytest.mark.database


@pytest.fixture
def scene(migrated_engine: Engine, tmp_path: Path) -> Iterator[Scene]:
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


def _status(
    engine: Engine,
    project_id: str,
    *,
    principal: str = PRINCIPAL,
    context_enabled: bool | None = None,
    now: Any = NOW,  # noqa: ANN401
) -> dict[str, Any]:
    with engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=principal,
            grants=None,
            now=now,
            mirror=UnregisteredProjectDocumentMirror(),
            context_enabled=context_enabled,
        )
        result: dict[str, Any] = reads.status(StatusRequest.build(project_id=project_id))
        return result


def _table_counts(engine: Engine) -> dict[str, int]:
    """Every native PDI table's whole row count (all Principals, all projects)."""
    with engine.connect() as connection:
        return {
            table.name: int(
                connection.execute(select(func.count()).select_from(table)).scalar_one()
            )
            for table in sorted(METADATA.tables.values(), key=lambda t: t.name)
            if table.name.startswith("project_document_")
        }


# --- consumer health (PLAT-18) ------------------------------------------------------------


def test_status_keeps_every_consumer_apart_before_any_native_work(scene: Scene) -> None:
    _ready(scene)
    consumers = _status(scene.engine, scene.project_id)["consumers"]
    assert {kind: block["readiness"] for kind, block in consumers["admission"].items()} == {
        "index": "ready",
        "enrichment": "ready",
        "content": "ready",
    }
    assert consumers["admission"]["index"]["last_success_utc"] is not None
    assert consumers["admission"]["index"]["failure_code"] is None
    # Admission being ready never reads as any downstream consumer being ready.
    assert consumers["extraction"]["readiness"] == "not_started"
    assert consumers["extraction"]["by_status"] == {}
    assert consumers["extraction"]["last_attempt_utc"] is None
    assert consumers["classification"]["readiness"] == "not_started"
    assert consumers["content_writer"] == {"readiness": "not_claimed"}
    assert consumers["semantic"]["readiness"] == "disabled"
    assert consumers["relations"]["readiness"] == "relations_not_built"
    assert consumers["mirror"]["readiness"] == "mirror_not_registered"
    assert consumers["context"] == {"readiness": "unknown"}
    assert _status(scene.engine, scene.project_id, context_enabled=False)["consumers"][
        "context"
    ] == {"readiness": "disabled"}
    assert _status(scene.engine, scene.project_id, context_enabled=True)["consumers"][
        "context"
    ] == {"readiness": "enabled"}


def test_status_reports_extraction_and_classification_progress_apart(
    cworld: CWorld,  # noqa: F811
) -> None:
    world = cworld.x.world
    project_id = world.project_id
    engine = world.engine
    before = _status(engine, project_id, now=world.clock.now)["consumers"]
    extraction = before["extraction"]
    # Jobs, not files: two files with identical bytes share one extraction job.
    # WP-PDI-22: the locked PDF waits for a password (deferred), never unsupported.
    assert extraction["by_status"] == {"deferred": 2, "staged": 4, "unsupported": 1}
    # The deferred jobs wait for an OCR engine and a password no retry supplies:
    # blocked, never pending forever and never ready.
    assert extraction["readiness"] == "blocked", extraction
    assert extraction["blocked_by_reason"] == {
        "ocr_engine_unavailable": 1,
        "password_required": 1,
    }
    assert sum(extraction["reasons"].values()) == 3
    assert all(code == code.lower() and " " not in code for code in extraction["reasons"])
    assert extraction["last_attempt_utc"] is not None
    assert extraction["last_success_utc"] is not None
    assert before["classification"]["readiness"] == "not_started"

    cworld.run()
    after = _status(engine, project_id, now=world.clock.now)["consumers"]
    classification = after["classification"]
    assert classification["readiness"] == "ready"
    assert classification["by_status"] == {"classified": 7}
    assert classification["by_model_state"]["not_requested"] >= 1
    assert classification["last_success_utc"] is not None
    # Extraction is untouched by classification: still its own readiness.
    assert after["extraction"] == extraction
    assert classification["model_readiness"] == "not_requested"

    # The model stage is folded in: waiting model work is pending, given-up is degraded.
    jobs = project_document_classification_jobs
    one = select(func.min(jobs.c.sha256)).where(
        jobs.c.project_id == project_id, jobs.c.model_state == "not_requested"
    )
    with engine.begin() as connection:
        target = connection.execute(one).scalar_one()
    for model_state, readiness in (("retry", "pending"), ("exhausted", "degraded")):
        with engine.begin() as connection:
            connection.execute(
                update(jobs)
                .where(jobs.c.project_id == project_id, jobs.c.sha256 == target)
                .values(model_state=model_state)
            )
        found = _status(engine, project_id, now=world.clock.now)["consumers"]["classification"]
        assert (found["readiness"], found["model_readiness"]) == (readiness, readiness)

    # A deferral a retry will move (a file read mid-change, retry time set) is pending.
    with engine.begin() as connection:
        connection.execute(
            update(project_document_extraction_jobs)
            .where(project_document_extraction_jobs.c.status == "deferred")
            .values(reason="source_changed", next_attempt_at=world.clock.now + timedelta(hours=1))
        )
    pending = _status(engine, project_id, now=world.clock.now)["consumers"]["extraction"]
    assert pending["readiness"] == "pending"
    assert pending["blocked_by_reason"] == {}

    # A failed job degrades the queue once nothing else waits, with its reason counted.
    with engine.begin() as connection:
        jobs = project_document_extraction_jobs
        connection.execute(
            update(jobs)
            .where(jobs.c.status == "deferred")
            .values(status="failed", reason="retries_exhausted", next_attempt_at=None)
        )
    degraded = _status(engine, project_id, now=world.clock.now)["consumers"]["extraction"]
    assert degraded["readiness"] == "degraded"
    assert degraded["reasons"]["retries_exhausted"] == 2  # both deferred jobs (WP-PDI-22)

    # The figures are the project's and the Principal's own.
    with engine.begin() as connection:
        repository = SqlProjectDocumentReads(connection)
        other_project = repository.consumer_health(PRINCIPAL, _project(engine))
        other_principal = repository.consumer_health(OTHER, project_id)
    for found in (other_project, other_principal):
        assert found is not None
        assert found.extraction.by_status == {}
        assert found.classification.by_status == {}
        assert found.writer is None


def test_the_writer_health_names_its_retry_and_then_its_success(scene: Scene) -> None:
    _ready(scene)
    with scene.engine.begin() as connection:
        connection.execute(
            insert(project_document_content_writer_states).values(
                principal_id=PRINCIPAL,
                project_id=scene.project_id,
                enabled=True,
                claimed_at=T0,
                attempts=2,
                failures=1,
                next_attempt_at=T0 + timedelta(hours=1),
                failure_code="cas_conflict",
                last_pass_at=T0,
                last_outcome="cas_conflict",
                updated_at=T0,
            )
        )
    writer = _status(scene.engine, scene.project_id)["consumers"]["content_writer"]
    assert writer["readiness"] == "retrying"
    assert (writer["failure_code"], writer["attempts"], writer["failures"]) == (
        "cas_conflict",
        2,
        1,
    )
    assert writer["next_attempt_utc"] == (T0 + timedelta(hours=1)).isoformat()
    with scene.engine.begin() as connection:
        connection.execute(
            update(project_document_content_writer_states).values(
                failure_code=None, next_attempt_at=None, last_outcome="published"
            )
        )
    assert _status(scene.engine, scene.project_id)["consumers"]["content_writer"]["readiness"] == (
        "ready"
    )


# --- retention, compaction and replay (PLAT-18) -------------------------------------------


def test_the_retention_dry_run_preserves_everything_and_deletes_nothing(scene: Scene) -> None:
    _ready(scene)
    before = _table_counts(scene.engine)
    plan = scene.service.retention(PRINCIPAL, scene.project_id)
    assert plan.policy == "preserve"
    assert plan.mode == "dry_run"
    assert plan.deletable == {}
    assert plan.admissions == {"active": 3}
    assert plan.retained["project_document_admissions"] == 3
    assert plan.retained["project_document_observations"] == before["project_document_observations"]
    assert plan.generations_since_checkpoint is not None
    assert plan.checkpoint_recommended is False
    for policy in ("delete_superseded", "compact", "", "PRESERVE"):
        with pytest.raises(RetentionRefusedError) as refused:
            scene.service.retention(PRINCIPAL, scene.project_id, policy=policy)
        assert refused.value.code == "policy_not_approved"
    assert _table_counts(scene.engine) == before
    # Another Principal's project is not found, exactly as an unknown one.
    with pytest.raises(Exception, match="not_found"):
        scene.service.retention(OTHER, scene.project_id)


def test_superseded_history_is_counted_and_kept(scene: Scene) -> None:
    _ready(scene)
    newer = scene.project.index(
        two_libraries(TEAM_ITEMS[:-1], SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    scene.settle()
    before = _table_counts(scene.engine)
    plan = scene.service.retention(PRINCIPAL, scene.project_id)
    assert sum(plan.admissions.values()) == 4
    assert plan.admissions.get("active") == 3
    assert plan.deletable == {}
    assert _table_counts(scene.engine) == before


def _admit_for_local(scene: Scene, *, content: bool = True) -> str:
    """A project of the CLI's own Principal (the local operator), admitted with CONTENT
    (or with its INDEX only)."""
    local = local_principal().principal_id
    project = SyntheticProject(scene.workspace / "local", _project(scene.engine, local))
    root = f"local/{SYNTHETIC_ROOT}"
    document = project.registry_document("1.0.0")
    document["project_root"] = root
    project.registry_bytes = json.dumps(document).encode()
    project.write("registry.json", project.registry_bytes)
    idx = project.index(two_libraries(TEAM_ITEMS, SHARED_ITEMS), observed="2026-12-01T00:00:00Z")
    project.point(INDEX, idx)
    if content:
        e1 = project.content_object(
            "Team", "E-1", "etag-e1", (("page:1", "Synthetic switchgear."),)
        )
        project.point(CONTENT, project.content([e1.upsert()], [e1], index=idx))
    scene.service.register(local, project.project_id, workspace_id="mcp", project_root=root)
    for kind in (INDEX, CONTENT) if content else (INDEX,):
        scene.service.set_enabled(local, project.project_id, kind, enabled=True)
    for _ in range(2):
        scene.clock.tick()
        scene.service.run(local)
    return project.project_id


def _cli(
    argv: list[str], url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setenv("MY_PA_DATABASE_URL", url)
    code = cli.main(argv)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0])


def test_the_cli_retention_checkpoint_and_rebuild_recover_without_loss(
    scene: Scene,
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_id = _admit_for_local(scene)
    database = make_url(cloned_database_url).database
    assert database is not None
    before = _table_counts(scene.engine)
    code, plan = _cli(
        ["retention", "--project-id", project_id], cloned_database_url, monkeypatch, capsys
    )
    assert code == 0
    assert (plan["policy"], plan["deletable"], plan["mode"]) == ("preserve", {}, "dry_run")
    assert plan["admissions"] == {"active": 2}
    code, refused = _cli(
        ["retention", "--project-id", project_id, "--policy", "delete_all"],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, refused) == (1, {"refused": "policy_not_approved"})
    assert _table_counts(scene.engine) == before

    for argv in (
        ["checkpoint", "--project-id", project_id],
        ["rebuild-content", "--project-id", project_id],
    ):
        code, line = _cli(
            [*argv, "--expected-database", "not_this_one"], cloned_database_url, monkeypatch, capsys
        )
        assert (code, line) == (1, {"refused": "target_mismatch"})

    code, line = _cli(
        ["checkpoint", "--project-id", project_id, "--expected-database", database],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert code == 0 and line["checkpoint"] is not None
    assert (line["outcome"], line["written"]) == ("written", True)
    # Idempotent: a second checkpoint at the same head writes nothing and says so.
    code, again = _cli(
        ["checkpoint", "--project-id", project_id, "--expected-database", database],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert code == 0
    assert again == {**line, "outcome": "already_at_head", "written": False}
    with scene.engine.connect() as connection:
        checkpoints = connection.execute(
            select(func.count())
            .select_from(project_document_content_checkpoints)
            .where(project_document_content_checkpoints.c.project_id == project_id)
        ).scalar_one()
    assert checkpoints >= 1
    passages_before = scene.service.current_passages(local_principal().principal_id, project_id)
    for extra in ([], ["--full"]):
        code, line = _cli(
            [
                "rebuild-content",
                "--project-id",
                project_id,
                *extra,
                "--expected-database",
                database,
            ],
            cloned_database_url,
            monkeypatch,
            capsys,
        )
        assert code == 0 and line["rebuilt_objects"] == 1 and line["full"] == bool(extra)
    assert (
        scene.service.current_passages(local_principal().principal_id, project_id)
        == passages_before
    )
    code, line = _cli(
        [
            "rebuild-content",
            "--project-id",
            _project(scene.engine),
            "--expected-database",
            database,
        ],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (1, {"refused": "not_found"})


def test_the_cli_status_carries_the_consumers_block(
    scene: Scene,
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_id = _admit_for_local(scene)
    code, status = _cli(
        ["status", "--project-id", project_id], cloned_database_url, monkeypatch, capsys
    )
    assert code == 0
    consumers = status["consumers"]
    assert set(consumers) == {
        "admission",
        "mirror",
        "relations",
        "extraction",
        "classification",
        "content_writer",
        "gateway_only",
    }
    assert consumers["admission"]["index"]["readiness"] == "ready"
    assert consumers["gateway_only"] == ["context", "semantic"]


def test_checkpoint_and_rebuild_refuse_while_the_admission_step_holds_the_lock(
    scene: Scene,
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_id = _admit_for_local(scene)
    database = make_url(cloned_database_url).database
    assert database is not None
    before = _table_counts(scene.engine)
    engine = create_engine(make_url(cloned_database_url))
    try:
        with single_flight(engine, key=cli.PDI_ADMISSION_LOCK_KEY) as held:
            assert held
            refused = [
                _cli(
                    [*argv, "--project-id", project_id, "--expected-database", database],
                    cloned_database_url,
                    monkeypatch,
                    capsys,
                )
                for argv in (["checkpoint"], ["rebuild-content"], ["rebuild-content", "--full"])
            ]
    finally:
        engine.dispose()
    assert refused == [(1, {"refused": "lock_held"})] * 3
    assert _table_counts(scene.engine) == before


def test_a_checkpoint_without_a_content_head_says_nothing_was_written(
    scene: Scene,
    cloned_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_id = _admit_for_local(scene, content=False)
    database = make_url(cloned_database_url).database
    assert database is not None
    code, line = _cli(
        ["checkpoint", "--project-id", project_id, "--expected-database", database],
        cloned_database_url,
        monkeypatch,
        capsys,
    )
    assert (code, line) == (
        0,
        {
            "checkpoint": None,
            "outcome": "no_content_head",
            "written": False,
            "project_id": project_id,
        },
    )


# --- durable restart, duplicate replay, pointer advance, suspend (section 13) -------------


def test_a_failure_its_backoff_and_the_last_good_head_survive_a_restart(scene: Scene) -> None:
    idx = _ready(scene)
    newer = scene.project.index(
        two_libraries(TEAM_ITEMS[:-1], SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    copy = scene.project.generation_dir(INDEX, newer) / "registry.json"
    copy.write_bytes(copy.read_bytes() + b"\n")
    scene.project.point(INDEX, newer)
    scene.settle()
    failed = scene.state(INDEX)
    assert failed.failure_code == "registry_mismatch"
    # A new process: a fresh service over the same database and workspace.
    restarted = _service(scene.engine, scene.store, scene.clock)  # type: ignore[arg-type]
    after = restarted.status(PRINCIPAL, scene.project_id).kinds[INDEX]
    assert (after.failure_code, after.attempts, after.next_attempt_at) == (
        failed.failure_code,
        failed.attempts,
        failed.next_attempt_at,
    )
    assert after.active_publication_id == idx
    assert after.readiness == "stale"
    scene.clock.tick(60)
    assert restarted.run(PRINCIPAL).counts["index_retry_wait"] == 1
    assert scene.head(INDEX) == idx
    # The last good head keeps serving its files.
    found = _call(scene, "search", SearchRequest.build(project_id=scene.project_id, query="pdf"))
    assert found["index_publication_id"] == idx
    assert "Same Team Copy.pdf" in {hit["name"] for hit in found["hits"]}


def test_an_unchanged_generation_pointed_again_is_no_duplicate(scene: Scene) -> None:
    idx = _ready(scene)
    admissions = scene.count(project_document_admissions)
    observations = scene.count(project_document_observations)
    # The producer rewrites its pointer (a new version) naming the same generation.
    scene.project.point(INDEX, idx, committed="2026-12-03T00:00:00Z")
    report = scene.settle()
    assert report["index_admitted"] == 0
    assert scene.count(project_document_admissions) == admissions
    assert scene.count(project_document_observations) == observations
    assert scene.head(INDEX) == idx
    assert scene.state(INDEX).readiness == "ready"


def test_a_pointer_advance_after_activation_is_stale_then_converges(scene: Scene) -> None:
    idx = _ready(scene)
    newer = scene.project.index(
        two_libraries(TEAM_ITEMS[:-1], SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    scene.run()  # the first observation: not stable yet
    status = _status(scene.engine, scene.project_id)
    index = status["kinds"]["index"]
    # The rewritten pointer is not stable yet: the head is behind it, never `ready`.
    assert index["pointer_state"] == "changing"
    assert index["active_publication_id"] == idx
    assert index["readiness"] == "stale"
    assert status["consumers"]["admission"]["index"]["readiness"] == "stale"
    assert status["index_publication_id"] == idx
    scene.run()
    converged = _status(scene.engine, scene.project_id)
    assert converged["kinds"]["index"]["active_publication_id"] == newer
    assert converged["kinds"]["index"]["readiness"] == "ready"


def test_a_pointer_gone_or_unreachable_after_activation_is_never_ready(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last good head stays served, but a pointer the pass cannot see is not `ready`."""
    idx = _ready(scene)
    pointer = scene.project.pointer_path(INDEX)
    saved = pointer.read_bytes()
    pointer.unlink()
    scene.run()
    gone = _status(scene.engine, scene.project_id)["kinds"]["index"]
    assert gone["pointer_state"] == "not_published"
    assert (gone["active_publication_id"], gone["readiness"]) == (idx, "stale")
    pointer.write_bytes(saved)

    def unreachable(*_args: object, **_kwargs: object) -> object:
        raise FileWorkspaceUnavailableError

    monkeypatch.setattr(scene.store.inner, "stat", unreachable)
    scene.run()
    down = _status(scene.engine, scene.project_id)["kinds"]["index"]
    assert down["pointer_state"] == "unavailable"
    assert (down["active_publication_id"], down["readiness"]) == (idx, "stale")
    monkeypatch.undo()
    scene.settle()
    assert _status(scene.engine, scene.project_id)["kinds"]["index"]["readiness"] == "ready"


def test_a_suspended_kind_keeps_its_last_good_head_and_resumes(scene: Scene) -> None:
    idx = _ready(scene)
    scene.service.set_enabled(PRINCIPAL, scene.project_id, INDEX, enabled=False)
    newer = scene.project.index(
        two_libraries(TEAM_ITEMS[:-1], SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    opened = len(scene.store.opened)
    assert scene.settle()["index_admitted"] == 0
    assert scene.head(INDEX) == idx
    assert not any(newer in path for path in scene.store.opened[opened:])
    found = _call(scene, "search", SearchRequest.build(project_id=scene.project_id, query="pdf"))
    assert found["index_publication_id"] == idx
    assert _status(scene.engine, scene.project_id)["kinds"]["index"]["enabled"] is False
    scene.service.set_enabled(PRINCIPAL, scene.project_id, INDEX, enabled=True)
    assert scene.settle()["index_admitted"] == 1
    assert scene.head(INDEX) == newer


# --- cursors (PLAT-13/17) -----------------------------------------------------------------


def test_a_cursor_from_another_project_is_refused_on_every_paged_read(
    scene: Scene, tmp_path: Path
) -> None:
    _ready(scene)
    other = _second_scene(scene, tmp_path)
    token = _call(
        scene, "search", SearchRequest.build(project_id=scene.project_id, query="pdf", limit=1)
    )["next_cursor"]
    assert token is not None
    with pytest.raises(ConflictError):
        _call(
            other,
            "search",
            SearchRequest.build(project_id=other.project_id, query="pdf", limit=1, cursor=token),
        )
    passages = _call(
        scene,
        "content_search",
        ContentSearchRequest.build(project_id=scene.project_id, query="switchgear", limit=1),
    )["next_cursor"]
    assert passages is not None
    for cursor, error in (
        (_tamper(passages), InvalidRequestError),
        (passages[:-3], InvalidRequestError),
    ):
        with pytest.raises(error):
            _call(
                scene,
                "content_search",
                ContentSearchRequest.build(
                    project_id=scene.project_id, query="switchgear", limit=1, cursor=cursor
                ),
            )
    with pytest.raises(ConflictError):
        _call(
            other,
            "content_search",
            ContentSearchRequest.build(
                project_id=other.project_id, query="switchgear", limit=1, cursor=passages
            ),
        )
    with pytest.raises(NotFoundError):
        _call(
            scene,
            "content_search",
            ContentSearchRequest.build(
                project_id=scene.project_id, query="switchgear", limit=1, cursor=passages
            ),
            principal=OTHER,
        )


def test_a_changes_cursor_is_bound_to_its_project(scene: Scene, tmp_path: Path) -> None:
    _publish(scene)
    scene.register(enable=ALL)
    scene.settle()
    team = tuple(
        Item(i.item_id, i.path + ".moved", i.etag, kind=i.kind) if i.kind != "folder" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    first = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id, limit=1))
    token = first["next_cursor"]
    assert token is not None
    other = _second_scene(scene, tmp_path)
    with pytest.raises(ConflictError):
        _call(
            other,
            "changes",
            ChangesRequest.build(project_id=other.project_id, limit=1, cursor=token),
        )
    with pytest.raises(InvalidRequestError):
        _call(
            scene,
            "changes",
            ChangesRequest.build(project_id=scene.project_id, limit=1, cursor=token[:-3]),
        )
