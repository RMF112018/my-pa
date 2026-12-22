"""WP-PDI-9: NAS mirror registration, observation and binding against a live server.

The `database` tier, on a disposable head-migrated clone: a real WP-PDI-1
admission of a synthetic INDEX (`mcp` workspace), a synthetic mirror tree and
sync receipts in a second files workspace (`work`), the real
`ProjectDocumentMirrors` pass over both, and the WP-PDI-3 reads through the real
`SqlProjectDocumentMirror`. Every name, id, eTag, path and byte is SYNTHETIC.
"""

from __future__ import annotations

import json
import os
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select

from my_pa.application.project_document_mirror import (
    MirrorRefusedError,
    MirrorSettings,
    ProjectDocumentMirrors,
)
from my_pa.application.project_document_reads import (
    CoverageRequest,
    ProjectDocumentReads,
    ReadRequest,
    StatusRequest,
)
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY, mirror_sessions
from my_pa.contracts.ports import FileWorkspaceStore, FileWorkspaceUnavailableError
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.quickxorhash import quickxorhash_b64
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.persistence.project_document_mirror import (
    SqlProjectDocumentMirror,
    SqlProjectDocumentMirrorStore,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    project_document_mirror_bindings,
    project_document_mirror_observations,
    project_document_mirror_receipt_rows,
    project_document_mirror_root_states,
)
from tests.database.test_project_documents import (
    OTHER,
    PRINCIPAL,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import DRIVES, Item, SyntheticProject, two_libraries

pytestmark = pytest.mark.database

TEAM: Final = DRIVES["Team"]
SHARED: Final = DRIVES["Shared"]
MIRROR: Final = "Synth/Mirror/SharePoint"
TEAM_DIR: Final = "Team Lib"
SHARED_DIR: Final = "Team Lib/Nested Shared"
RECEIPT_AT: Final = "2026-12-11T12:00:00Z"
NFC_NAME: Final = unicodedata.normalize("NFC", "Café.pdf")
NFD_NAME: Final = unicodedata.normalize("NFD", NFC_NAME)


def g(n: int, version: int) -> str:
    """A synthetic SharePoint-shaped eTag `{GUID},N`."""
    return f"{{{n:08X}-0000-4000-8000-000000000000}},{version}"


TEAM_ITEMS: Final = (
    Item("V-1", "Team/A/verified.pdf", g(1, 3)),
    Item("C-1", "Team/A/conflict.pdf", g(2, 2)),
    Item("SA-1", "Team/B/older.pdf", g(3, 5)),
    Item("MA-1", "Team/B/newer.pdf", g(4, 1)),
    Item("M-1", "Team/B/missing.pdf", g(5, 1)),
    Item("P-1", "Team/B/pending.pdf", g(6, 1), modified="2026-12-12T00:00:00Z"),
    Item("D-1", "Team/C/Dup.pdf", g(7, 1)),
    Item("D-2", "Team/C/dup.pdf", g(8, 1)),
    Item("U-1", f"Team/C/{NFC_NAME}", g(9, 1)),
    Item("N-1", "Team/D/norow.pdf", g(10, 1)),
    Item("L-1", "Team/Shared Lookalike/T.pdf", g(11, 1)),
)
SHARED_ITEMS: Final = (Item("S-1", "Shared/S.pdf", g(12, 1)),)

#: library-relative path -> (bytes on the mirror, receipt eTag, receipt bytes) for Team.
#: `None` bytes: no local file; `None` receipt eTag: no receipt row.
TEAM_MIRROR: Final[dict[str, tuple[bytes | None, str | None, bytes | None]]] = {
    "A/verified.pdf": (b"verified bytes", g(1, 3), b"verified bytes"),
    # Same length, other bytes: a real conflict (another length would be `stale`).
    "A/conflict.pdf": (b"nas bytes", g(2, 2), b"sat bytes"),
    "B/older.pdf": (b"older bytes", g(3, 4), b"older bytes"),
    "B/newer.pdf": (b"newer bytes", g(4, 2), b"newer bytes"),
    "B/missing.pdf": (None, g(5, 1), b"gone bytes"),
    "C/Dup.pdf": (b"dup bytes", g(7, 1), b"dup bytes"),
    f"C/{NFD_NAME}": (b"cafe bytes", g(9, 1), b"cafe bytes"),
    "D/norow.pdf": (b"no row bytes", None, None),
    "Shared Lookalike/T.pdf": (b"team lookalike", g(11, 1), b"team lookalike"),
    "Z/extra.pdf": (b"extra", None, None),
    "_MossAIc/index/x.tsv": (b"generated", None, None),
    "A/~$verified.pdf": (b"lock", None, None),
    "A/upload.tmp": (b"tmp", None, None),
}
SHARED_MIRROR: Final[dict[str, tuple[bytes | None, str | None, bytes | None]]] = {
    "S.pdf": (b"shared bytes", g(12, 1), b"shared bytes"),
}


class _Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def tick(self, seconds: int = 900) -> None:
        self.now += timedelta(seconds=seconds)


@dataclass
class World:
    engine: Engine
    project: SyntheticProject
    work: Path
    mcp_store: _CountingStore
    work_store: _CountingStore
    clock: _Clock
    admission: Any
    settings: MirrorSettings = field(default_factory=lambda: MirrorSettings(settle_seconds=0))

    @property
    def project_id(self) -> str:
        return self.project.project_id

    def stores(self, workspace_id: str) -> FileWorkspaceStore:
        if workspace_id == "mcp":
            return self.mcp_store  # type: ignore[return-value]
        if workspace_id == "work":
            return self.work_store  # type: ignore[return-value]
        raise LookupError(workspace_id)

    def mirrors(self, **overrides: object) -> ProjectDocumentMirrors:
        settings = MirrorSettings(**{**_fields(self.settings), **overrides})  # type: ignore[arg-type]
        return ProjectDocumentMirrors(
            stores=self.stores,
            sessions=mirror_sessions(self.engine),
            settings=settings,
            clock=self.clock,
            lock=lambda: single_flight(self.engine, key=PDI_MIRROR_LOCK_KEY),
        )

    def admit(self, team: tuple[Item, ...] = TEAM_ITEMS) -> None:
        idx = self.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-01T00:00:00Z")
        self.project.point(PublicationKind.INDEX, idx)
        for _ in range(2):
            self.clock.tick()
            self.admission.run(PRINCIPAL)

    def register_pdi(self) -> None:
        self.admission.register(
            PRINCIPAL,
            self.project_id,
            workspace_id="mcp",
            project_root="Synthetic/PDI/TST/DOCUMENT_INTELLIGENCE",
        )
        self.admission.set_enabled(PRINCIPAL, self.project_id, PublicationKind.INDEX, enabled=True)

    def register_mirrors(self, *, enable: bool = True) -> None:
        service = self.mirrors()
        for side, drive, subroot, prefix in (
            ("Team", TEAM, TEAM_DIR, "Team"),
            ("Shared", SHARED, SHARED_DIR, "Shared"),
        ):
            service.register(
                PRINCIPAL,
                self.project_id,
                drive_id=drive,
                library_side=side,
                workspace_id="work",
                mirror_root=MIRROR,
                library_subroot=subroot,
                receipt_dir=f"_mypa_sync_receipts/{subroot.rsplit('/', 1)[-1]}",
                source_prefix=prefix,
            )
            if enable:
                service.set_enabled(PRINCIPAL, self.project_id, drive, enabled=True)

    def run(self, **overrides: object) -> dict[str, int]:
        self.clock.tick()
        return dict(self.mirrors(**overrides).run(PRINCIPAL).counts)

    def bindings(self, drive: str = TEAM) -> dict[str, tuple[str, str]]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(
                    project_document_mirror_bindings.c.item_id,
                    project_document_mirror_bindings.c.status,
                    project_document_mirror_bindings.c.reason,
                ).where(
                    project_document_mirror_bindings.c.project_id == self.project_id,
                    project_document_mirror_bindings.c.drive_id == drive,
                )
            ).all()
        return {row.item_id: (row.status, row.reason) for row in rows}

    def read(
        self,
        method: str,
        request: object,
        principal: str = PRINCIPAL,
        grants: list[tuple[str, str | None]] | None = None,
    ) -> Any:  # noqa: ANN401
        with self.engine.begin() as connection:
            reads = ProjectDocumentReads(
                SqlProjectDocumentReads(connection),
                principal_id=principal,
                grants=grants,
                now=self.clock.now,
                mirror=SqlProjectDocumentMirror(connection),
            )
            return getattr(reads, method)(request)


def _fields(settings: MirrorSettings) -> dict[str, object]:
    return {name: getattr(settings, name) for name in MirrorSettings.__dataclass_fields__}


def _write(base: Path, entries: dict[str, tuple[bytes | None, str | None, bytes | None]]) -> None:
    for relative, (data, _etag, _seen) in entries.items():
        if data is None:
            continue
        target = base / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _receipt(
    entries: dict[str, tuple[bytes | None, str | None, bytes | None]], *, dropped: int = 0
) -> bytes:
    rows = [
        {
            "path": relative,
            "local_size": len(seen or b""),
            "local_mtime_utc": RECEIPT_AT,
            "binding": "matched",
            "resource_id": f"SYNTHETIC!{index}",
            "etag": etag,
            "db_size": len(seen or b""),
            "db_last_change": 0,
            "file_status": 0,
            "local_hash": quickxorhash_b64(seen or b""),
            "local_hash_algorithm": 5,
        }
        for index, (relative, (_data, etag, seen)) in enumerate(sorted(entries.items()))
        if etag is not None
    ]
    header = {
        "receipt_version": "mypa-onedrive-sync-receipt-v1",
        "generated_utc": RECEIPT_AT,
        "local_root_name": "synthetic",
        "listed_files": len(rows),
        "matched_files": len(rows),
        "sync_db": "synthetic",
        "path_prefix_dropped": dropped,
    }
    lines = [json.dumps({"header": header})] + [json.dumps(row) for row in rows]
    return ("\n".join(lines) + "\n").encode()


def _put_receipt(work: Path, name: str, data: bytes) -> None:
    target = work / MIRROR / "_mypa_sync_receipts" / name / "latest.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _snapshot(root: Path) -> dict[str, tuple[int, int, bytes]]:
    found = {}
    for directory, _dirs, files in os.walk(root):
        for name in files:
            path = Path(directory) / name
            status = path.stat()
            found[str(path.relative_to(root))] = (
                status.st_size,
                status.st_mtime_ns,
                path.read_bytes(),
            )
    return found


@pytest.fixture
def world(migrated_engine: Engine, tmp_path: Path) -> Iterator[World]:
    mcp = tmp_path / "mcp"
    work = tmp_path / "work"
    mcp.mkdir()
    work.mkdir()
    project = SyntheticProject(mcp, _project(migrated_engine))
    mcp_store = _CountingStore(FilesystemFileWorkspaceStore(mcp, disk_reserve_bytes=0))
    work_store = _CountingStore(FilesystemFileWorkspaceStore(work, disk_reserve_bytes=0))
    clock = _Clock()
    _write(work / MIRROR / TEAM_DIR, TEAM_MIRROR)
    _write(work / MIRROR / SHARED_DIR, SHARED_MIRROR)
    _put_receipt(work, "Team Lib", _receipt(TEAM_MIRROR))
    _put_receipt(work, "Nested Shared", _receipt(SHARED_MIRROR))
    admission = _service(migrated_engine, mcp_store, clock)  # type: ignore[arg-type]
    yield World(migrated_engine, project, work, mcp_store, work_store, clock, admission)


def _ready(world: World) -> None:
    world.register_pdi()
    world.admit()
    world.register_mirrors()


EXPECTED: Final = {
    "V-1": ("verified", "receipt_etag_and_quickxorhash_v1"),
    "C-1": ("conflict", "same_etag_other_bytes"),
    "SA-1": ("source_ahead", "index_newer_than_mirror"),
    "MA-1": ("mirror_ahead", "mirror_newer_than_index"),
    "M-1": ("missing_local", "receipt_lists_path"),
    "P-1": ("pending_sync", "not_yet_synced"),
    "D-1": ("ambiguous", "duplicate_source_paths"),
    "D-2": ("ambiguous", "duplicate_source_paths"),
    "U-1": ("verified", "receipt_etag_and_quickxorhash_v1"),
    "N-1": ("candidate", "receipt_row_missing"),
    "L-1": ("verified", "receipt_etag_and_quickxorhash_v1"),
}


# --- the pass -------------------------------------------------------------------------


def test_one_pass_binds_every_item_with_its_own_status(world: World) -> None:
    _ready(world)
    before = _snapshot(world.work)
    counts = world.run()
    assert counts["receipts_accepted"] == 2
    assert world.bindings(TEAM) == EXPECTED
    assert world.bindings(SHARED) == {"S-1": ("verified", "receipt_etag_and_quickxorhash_v1")}
    # Read only: not a byte, name or mtime of the mirror changed.
    assert _snapshot(world.work) == before
    # Excluded names and the nested Shared root were never observed under Team.
    with world.engine.connect() as connection:
        team_paths = set(
            connection.execute(
                select(project_document_mirror_observations.c.path).where(
                    project_document_mirror_observations.c.drive_id == TEAM
                )
            ).scalars()
        )
    assert not any(
        part in path for path in team_paths for part in ("_MossAIc", "~$", ".tmp", "Nested Shared")
    )
    assert f"{MIRROR}/{TEAM_DIR}/Shared Lookalike/T.pdf" in team_paths


def test_unchanged_files_are_never_hashed_again(world: World) -> None:
    _ready(world)
    world.run()
    opened = world.work_store.opens
    counts = world.run()
    assert world.work_store.opens == opened
    assert counts.get("hash_hashed", 0) == 0
    assert counts.get("bindings_changed", 0) == counts.get("bindings_inserted", 0) == 0
    assert world.bindings(TEAM) == EXPECTED


def test_a_changed_file_is_rehashed_and_rebound(world: World) -> None:
    _ready(world)
    world.run()
    target = world.work / MIRROR / TEAM_DIR / "A/verified.pdf"
    target.write_bytes(b"VERIFIED BYTES")  # same length, other bytes
    world.run()
    assert world.bindings(TEAM)["V-1"] == ("conflict", "same_etag_other_bytes")
    target.write_bytes(b"edited on the NAS, longer")  # the NAS copy differs in length
    world.run()
    assert world.bindings(TEAM)["V-1"] == ("stale", "receipt_newer_than_local")


def test_a_file_that_changes_while_read_is_never_promoted(world: World) -> None:
    _ready(world)
    target = world.work / MIRROR / TEAM_DIR / "A/verified.pdf"
    inner = world.work_store.inner

    class Racing(_CountingStore):
        def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
            reader = inner.open_download(path, **kwargs)
            if path.endswith("A/verified.pdf"):
                with target.open("ab") as handle:
                    handle.write(b" still copying")
            return reader

    world.work_store = Racing(inner)
    counts = world.run()
    assert counts["hash_unstable"] == 1
    assert world.bindings(TEAM)["V-1"] == ("pending_sync", "awaiting_stable_hash")
    # Settled now: the next pass hashes the whole new bytes, which the receipt never saw.
    world.work_store = _CountingStore(inner)
    world.run()
    assert world.bindings(TEAM)["V-1"] == ("stale", "receipt_newer_than_local")


def test_the_budgets_bound_one_pass_and_later_passes_continue(world: World) -> None:
    _ready(world)
    counts = world.run(max_files_hashed=2)
    assert counts["hash_hashed"] == 2
    assert counts["hash_deferred_budget"] > 0
    pending = [s for s, _ in world.bindings(TEAM).values() if s == "pending_sync"]
    assert len(pending) > 1
    for _ in range(10):
        world.run(max_files_hashed=2)
    assert world.bindings(TEAM) == EXPECTED


def test_an_unsettled_file_waits(world: World) -> None:
    _ready(world)
    counts = world.run(settle_seconds=3600)
    assert counts["hash_unsettled"] > 0
    assert counts.get("hash_hashed", 0) == 0
    assert world.bindings(TEAM)["V-1"] == ("pending_sync", "awaiting_stable_hash")
    world.clock.tick(3600)
    world.run(settle_seconds=3600)
    assert world.bindings(TEAM)["V-1"][0] == "verified"


def test_an_invalid_newer_receipt_keeps_the_last_accepted_evidence(world: World) -> None:
    _ready(world)
    world.run()
    _put_receipt(world.work, "Team Lib", _receipt(TEAM_MIRROR)[:-1])
    counts = world.run()
    assert counts["receipt_incomplete"] == 1
    listed = {root.drive_id: state for root, state in world.mirrors().list_roots(PRINCIPAL)}
    assert listed[TEAM].receipt_state == "accepted"
    assert listed[TEAM].receipt_code == "receipt_incomplete"
    assert world.bindings(TEAM)["V-1"][0] == "verified"


def test_an_index_advance_reconciles_without_rereading_bytes(world: World) -> None:
    _ready(world)
    world.run()
    opened = world.work_store.opens
    advanced = tuple(
        Item("V-1", "Team/A/verified.pdf", g(1, 4)) if item.item_id == "V-1" else item
        for item in TEAM_ITEMS
    )
    world.admit(advanced)
    world.run()
    assert world.bindings(TEAM)["V-1"] == ("source_ahead", "index_newer_than_mirror")
    assert world.work_store.opens == opened


def test_disabling_a_root_revokes_its_bindings(world: World) -> None:
    _ready(world)
    world.run()
    world.mirrors().set_enabled(PRINCIPAL, world.project_id, SHARED, enabled=False)
    assert world.bindings(SHARED) == {"S-1": ("revoked", "root_disabled")}
    coverage = world.read("coverage", CoverageRequest.build(project_id=world.project_id))
    block = coverage["original_mirror_coverage"]
    assert block["missing_coverage"] == [
        {"library_side": "Shared", "drive_id": SHARED, "reason": "mirror_not_registered"}
    ]
    read = world.read(
        "read", ReadRequest.build(project_id=world.project_id, drive_id=SHARED, item_id="S-1")
    )
    assert read["original_mirror"]["status"] == "unbound"


def test_a_project_without_an_admitted_index_reports_it_honestly(world: World) -> None:
    world.register_pdi()
    world.register_mirrors()
    world.run()
    status = world.read("status", StatusRequest.build(project_id=world.project_id))
    block = status["original_mirror_coverage"]
    assert block["readiness"] == "registered"
    assert block["missing_coverage"] == [
        {"library_side": None, "drive_id": None, "reason": "index_not_admitted"}
    ]
    assert block["verified"] == 0
    assert {lib["local"]["files"] for lib in block["libraries"]} == {1, 9}


# --- the reads (PDI-PLAT-24) ----------------------------------------------------------


def test_only_a_verified_binding_is_available_and_resolves_to_its_exact_bytes(
    world: World,
) -> None:
    _ready(world)
    world.run()
    read = world.read(
        "read", ReadRequest.build(project_id=world.project_id, drive_id=TEAM, item_id="V-1")
    )
    block = read["original_mirror"]
    assert block["status"] == "available"
    assert block["is_live_source_read"] is False
    path = f"{MIRROR}/{TEAM_DIR}/A/verified.pdf"
    assert block["path"] == path and block["workspace_id"] == "work"
    assert block["source_etag"] == g(1, 3)
    arguments = block["resolve_with"]["arguments"]
    assert arguments["expected_version"] == world.work_store.stat(path).version
    reader = world.work_store.open_download(path, expected_version=arguments["expected_version"])
    try:
        assert b"".join(reader.read_range(0, reader.size)) == b"verified bytes"
    finally:
        reader.close()
    for item, status in (("C-1", "unbound"), ("M-1", "missing"), ("SA-1", "changed")):
        other = world.read(
            "read", ReadRequest.build(project_id=world.project_id, drive_id=TEAM, item_id=item)
        )["original_mirror"]
        assert other["status"] == status, item
        assert "path" not in other and "resolve_with" not in other


def test_a_mirrored_file_changed_after_binding_is_not_available(world: World) -> None:
    _ready(world)
    world.run()
    (world.work / MIRROR / TEAM_DIR / "A/verified.pdf").write_bytes(b"edited on the NAS")
    with world.engine.begin() as connection:
        # The next pass has not run: the binding row is still `verified`, but its
        # observation is about to move; simulate the listing having seen the edit.
        connection.execute(
            project_document_mirror_observations.update()
            .where(project_document_mirror_observations.c.path.like("%A/verified.pdf"))
            .values(version="fv1_" + "e" * 64)
        )
    read = world.read(
        "read", ReadRequest.build(project_id=world.project_id, drive_id=TEAM, item_id="V-1")
    )
    assert read["original_mirror"]["status"] == "changed"


def test_coverage_counts_every_status_per_library(world: World) -> None:
    _ready(world)
    world.run()
    block = world.read("coverage", CoverageRequest.build(project_id=world.project_id))[
        "original_mirror_coverage"
    ]
    assert block["readiness"] == "registered"
    assert block["evidence_basis"] == "sync_receipt_etag_and_quickxorhash"
    assert block["verified"] == 4
    assert block["conflicting"] == 1 and block["missing"] == 1
    assert block["by_status"]["ambiguous"] == 2
    assert block["by_status"]["candidate"] == 1
    assert block["missing_coverage"] == []
    team = next(lib for lib in block["libraries"] if lib["drive_id"] == TEAM)
    assert team["receipt"]["state"] == "accepted"
    assert team["local"]["unmapped"] == 1
    assert team["prefix_evidence"]["suggested_prefix_segments"] == 1
    assert block["last_sync_observed_utc"] == "2026-12-11T12:00:00+00:00"


def test_no_other_principal_sees_the_mirror(world: World) -> None:
    _ready(world)
    world.run()
    with world.engine.begin() as connection:
        mirror = SqlProjectDocumentMirror(connection)
        assert mirror.mirror_registered(OTHER, world.project_id) is False
        assert mirror.mirror_binding(OTHER, world.project_id, TEAM, "V-1") is None
        assert mirror.mirror_coverage(OTHER, world.project_id) is None
        assert mirror.mirror_binding(PRINCIPAL, world.project_id, TEAM, "V-1") is not None


# --- registration (PDI-PLAT-19) -------------------------------------------------------


def _register(world: World, **overrides: object) -> Any:  # noqa: ANN401
    arguments: dict[str, object] = {
        "drive_id": TEAM,
        "library_side": "Team",
        "workspace_id": "work",
        "mirror_root": MIRROR,
        "library_subroot": TEAM_DIR,
        "receipt_dir": "_mypa_sync_receipts/Team Lib",
        **overrides,
    }
    return world.mirrors().register(PRINCIPAL, world.project_id, **arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"drive_id": "b!not-in-the-registry"}, "drive_not_in_registry"),
        ({"library_side": "Shared"}, "drive_not_in_registry"),
        ({"library_side": "Precon"}, "drive_not_in_registry"),
        ({"library_subroot": "No Such Library"}, "library_root_missing"),
        ({"library_subroot": "../escape"}, "invalid_path"),
        ({"mirror_root": "/absolute"}, "invalid_path"),
        ({"workspace_id": "elsewhere"}, "workspace_unavailable"),
    ],
)
def test_registration_refuses_what_the_registry_and_workspace_do_not_prove(
    world: World, overrides: dict[str, object], code: str
) -> None:
    world.register_pdi()
    with pytest.raises(MirrorRefusedError) as refused:
        _register(world, **overrides)
    assert refused.value.code == code


def test_registration_needs_a_registered_project_and_starts_disabled(world: World) -> None:
    with pytest.raises(MirrorRefusedError) as refused:
        _register(world)
    assert refused.value.code == "not_found"
    world.register_pdi()
    _register(world)
    [(root, _state)] = world.mirrors().list_roots(PRINCIPAL)
    assert root.enabled is False
    assert root.library_name == "Synthetic Team Library"
    assert "_MossAIc" in root.exclusions
    assert world.run().get("roots", 0) == 0
    with world.engine.connect() as connection:
        assert (
            SqlProjectDocumentMirror(connection).mirror_registered(PRINCIPAL, world.project_id)
            is False
        )
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_mirror_observations)
            ).scalar_one()
            == 0
        )


def test_a_change_after_the_last_chunk_is_caught_by_the_re_stat(world: World) -> None:
    _ready(world)
    target = world.work / MIRROR / TEAM_DIR / "A/verified.pdf"
    inner = world.work_store.inner

    class Reader:
        def __init__(self, wrapped: Any) -> None:  # noqa: ANN401
            self.wrapped = wrapped
            self.size = wrapped.size
            self.version = wrapped.version

        def read_range(self, start: int, length: int) -> Iterator[bytes]:
            yield from self.wrapped.read_range(start, length)
            # Every chunk was served under the pinned version; the copy then moves on.
            with target.open("ab") as handle:
                handle.write(b" more")

        def close(self) -> None:
            self.wrapped.close()

    class LateChange(_CountingStore):
        def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
            reader = inner.open_download(path, **kwargs)
            return Reader(reader) if path.endswith("A/verified.pdf") else reader

    world.work_store = LateChange(inner)
    counts = world.run()
    assert counts["hash_unstable"] == 1
    assert world.bindings(TEAM)["V-1"] == ("pending_sync", "awaiting_stable_hash")


def test_an_incomplete_listing_forgets_nothing_and_decides_nothing(world: World) -> None:
    _ready(world)
    world.run()
    with world.engine.connect() as connection:
        before = connection.execute(
            select(func.count()).select_from(project_document_mirror_observations)
        ).scalar_one()
    counts = world.run(max_entries=2)
    assert counts["listing_incomplete"] == 1  # Team; the one-file Shared root completes
    with world.engine.connect() as connection:
        after = connection.execute(
            select(func.count()).select_from(project_document_mirror_observations)
        ).scalar_one()
    assert after == before
    assert world.bindings(TEAM) == EXPECTED


def test_a_dry_run_writes_and_hashes_nothing(world: World) -> None:
    _ready(world)
    report = world.mirrors().run(PRINCIPAL, dry_run=True)
    assert world.work_store.opens == 2  # the two receipts, nothing else
    assert world.bindings(TEAM) == {}
    with world.engine.connect() as connection:
        assert (
            connection.execute(
                select(func.count()).select_from(project_document_mirror_observations)
            ).scalar_one()
            == 0
        )
    team = next(root for root in report.roots if root["drive_id"] == TEAM)
    assert team["by_status"]["pending_sync"] >= 1  # unhashed files wait
    assert team["prefix_evidence"]["receipt_prefix_dropped"] == 0


def test_a_changed_registry_must_be_re_registered_first(world: World) -> None:
    world.register_pdi()
    registry = world.project.root / "registry.json"
    registry.write_bytes(registry.read_bytes().replace(b'"1.0.0"', b'"1.0.1"'))
    with pytest.raises(MirrorRefusedError) as refused:
        _register(world)
    assert refused.value.code == "registry_changed"


def test_a_first_incomplete_listing_claims_nothing_missing(world: World) -> None:
    """Unlisted files are not absent: no binding is decided from a partial listing."""
    _ready(world)
    world.run(max_entries=2)
    assert world.bindings(TEAM) == {}
    assert world.bindings(SHARED) == {"S-1": ("verified", "receipt_etag_and_quickxorhash_v1")}


# --- corrective cycle 1 ---------------------------------------------------------------


def _count(world: World, table: Any, drive: str) -> int:  # noqa: ANN401
    with world.engine.connect() as connection:
        return connection.execute(
            select(func.count()).select_from(table).where(table.c.drive_id == drive)
        ).scalar_one()


def _binding(world: World, item: str) -> Any:  # noqa: ANN401
    with world.engine.connect() as connection:
        return SqlProjectDocumentMirror(connection).mirror_binding(
            PRINCIPAL, world.project_id, TEAM, item
        )


def test_an_item_that_left_the_index_is_not_served_before_the_next_pass(world: World) -> None:
    """Review M1: the binding row is still `verified`; the read must not serve it."""
    _ready(world)
    world.run()
    world.admit(tuple(item for item in TEAM_ITEMS if item.item_id != "V-1"))
    assert world.bindings(TEAM)["V-1"][0] == "verified"  # no pass since
    read = world.read(
        "read", ReadRequest.build(project_id=world.project_id, drive_id=TEAM, item_id="V-1")
    )
    assert read["original_mirror"]["status"] == "changed"
    assert "resolve_with" not in read["original_mirror"]
    binding = _binding(world, "V-1")
    assert binding is not None and binding.unchanged_since_binding is False


def test_an_index_advance_withdraws_the_binding_before_the_next_pass(world: World) -> None:
    _ready(world)
    world.run()
    assert _binding(world, "V-1").unchanged_since_binding is True
    world.admit(
        tuple(
            Item("V-1", "Team/A/verified.pdf", g(1, 4)) if item.item_id == "V-1" else item
            for item in TEAM_ITEMS
        )
    )
    assert _binding(world, "V-1").unchanged_since_binding is False


def test_re_registering_unchanged_keeps_the_switch_and_the_evidence(world: World) -> None:
    """Review M2, the no-op half: the stored switch is reported and nothing is lost."""
    _ready(world)
    world.run()
    observed = _count(world, project_document_mirror_observations, TEAM)
    record = _register(world, source_prefix="Team")
    assert record.enabled is True
    assert world.bindings(TEAM) == EXPECTED
    assert _count(world, project_document_mirror_observations, TEAM) == observed > 0
    assert _binding(world, "V-1").unchanged_since_binding is True


def test_re_registering_with_another_meaning_disables_and_forgets(world: World) -> None:
    """Review M2: evidence gathered under the old registration is never carried over."""
    _ready(world)
    world.run()
    record = _register(world, source_prefix="Team/A")
    assert record.enabled is False
    assert set(world.bindings(TEAM).values()) == {("revoked", "root_reregistered")}
    assert _count(world, project_document_mirror_observations, TEAM) == 0
    assert _count(world, project_document_mirror_receipt_rows, TEAM) == 0
    listed = {root.drive_id: (root, state) for root, state in world.mirrors().list_roots(PRINCIPAL)}
    root, state = listed[TEAM]
    assert root.enabled is False and root.source_prefix == "Team/A"
    assert state.receipt_state == "absent" and state.last_reconciled_at is None
    # The other root is untouched.
    assert world.bindings(SHARED) == {"S-1": ("verified", "receipt_etag_and_quickxorhash_v1")}
    read = world.read(
        "read", ReadRequest.build(project_id=world.project_id, drive_id=TEAM, item_id="V-1")
    )
    assert read["original_mirror"]["status"] != "available"


@pytest.mark.parametrize("action", ["register", "enable", "disable"])
def test_registration_and_the_switch_wait_for_the_step_lock(world: World, action: str) -> None:
    """Review L1: never interleaved with a pass."""
    _ready(world)
    with single_flight(world.engine, key=PDI_MIRROR_LOCK_KEY) as held:
        assert held
        with pytest.raises(MirrorRefusedError) as refused:
            if action == "register":
                _register(world, source_prefix="Team")
            else:
                world.mirrors().set_enabled(
                    PRINCIPAL, world.project_id, TEAM, enabled=action == "enable"
                )
    assert refused.value.code == "lock_held"


def test_a_disable_during_a_pass_is_never_overwritten(world: World) -> None:
    """Review L1: the pass writes bindings only while the root is still enabled."""
    _ready(world)
    world.run()
    world.mirrors().set_enabled(PRINCIPAL, world.project_id, TEAM, enabled=False)
    world.mirrors().set_enabled(PRINCIPAL, world.project_id, TEAM, enabled=True)
    inner = world.work_store.inner
    engine = world.engine
    project = world.project_id

    class DisablingStore(_CountingStore):
        def list_directory(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
            if path.endswith(TEAM_DIR):
                # An operator disable that lands mid-pass (bypassing the lock).
                with engine.begin() as connection:
                    SqlProjectDocumentMirrorStore(connection).set_root_enabled(
                        PRINCIPAL, project, TEAM, enabled=False, now=datetime.now(UTC)
                    )
            return inner.list_directory(path, **kwargs)

    world.work_store = DisablingStore(inner)
    counts = world.run()
    assert counts["root_disabled_during_pass"] == 1
    assert set(world.bindings(TEAM).values()) == {("revoked", "root_disabled")}


def test_coverage_detail_needs_the_file_read(world: World) -> None:
    """Review L2: aggregates ungated, per-library detail gated."""
    _ready(world)
    world.run()
    world.mirrors().set_enabled(PRINCIPAL, world.project_id, SHARED, enabled=False)
    request = CoverageRequest.build(project_id=world.project_id)
    granted = world.read("coverage", request)["original_mirror_coverage"]
    ungated = world.read("coverage", request, grants=[("project_documents.coverage", None)])[
        "original_mirror_coverage"
    ]
    assert granted["library_detail"] == "available" and granted["libraries"]
    assert ungated["library_detail"] == "restricted" and ungated["libraries"] == []
    assert ungated["missing_coverage"] == [{"reason": "mirror_not_registered", "count": 1}]
    assert ungated["by_status"] == granted["by_status"]
    assert ungated["verified"] == granted["verified"] == 3
    assert TEAM not in repr(ungated) and SHARED not in repr(ungated)


def test_new_files_are_hashed_before_unstable_retries_which_back_off(world: World) -> None:
    """Review L3: an unreadable file never starves the queue."""
    _ready(world)
    inner = world.work_store.inner

    class Unreadable(_CountingStore):
        def open_download(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
            self.opened.append(path)
            if path.endswith("A/conflict.pdf"):
                raise FileWorkspaceUnavailableError
            return inner.open_download(path, **kwargs)

    store = Unreadable(inner)
    world.work_store = store
    first = world.run()
    assert first["hash_unstable"] == 1
    # A new file appears; one file of budget: the new file wins over the retry.
    (world.work / MIRROR / TEAM_DIR / "A/new.pdf").write_bytes(b"new")
    store.opened.clear()
    world.run(max_files_hashed=1)
    assert [path.rsplit("/", 1)[-1] for path in store.opened] == ["new.pdf"]
    # Retried once its backoff has passed ...
    store.opened.clear()
    world.run()
    assert [path.rsplit("/", 1)[-1] for path in store.opened] == ["conflict.pdf"]
    # ... and not again within the backoff window.
    store.opened.clear()
    world.clock.tick(10)
    counts = dict(world.mirrors().run(PRINCIPAL).counts)
    assert counts["hash_backing_off"] == 1
    assert store.opened == []


def test_a_file_over_the_pass_budget_is_hashed_alone_never_refused(world: World) -> None:
    """WP-NIX-3 (full capture; was review L3's refusal): one oversized file per pass."""
    _ready(world)
    first = world.run(max_bytes_hashed=9)
    assert first["hash_oversize_alone"] == 1
    assert first["hash_hashed"] == 1
    for _ in range(40):
        counts = world.run(max_bytes_hashed=9)
        assert counts.get("hash_hashed", 0) <= 1
        if not counts.get("hash_deferred_budget"):
            break
    assert world.bindings(TEAM)["V-1"] == EXPECTED["V-1"]


def test_a_size_refusal_under_a_lower_bound_is_lifted_when_the_bound_rises(
    world: World,
) -> None:
    """WP-NIX-3: an unchanged file refused by size is observed again, not left refused."""
    _ready(world)
    world.run(max_file_bytes=1)
    assert world.bindings(TEAM)["V-1"] == ("unsupported", "too_large")
    world.run()
    assert world.bindings(TEAM)["V-1"] == EXPECTED["V-1"]


class _ReadOnly:
    """A files store that raises on anything but stat, listing and download."""

    ALLOWED: Final = frozenset({"stat", "list_directory", "open_download"})

    def __init__(self, inner: FileWorkspaceStore) -> None:
        self.inner = inner
        self.opens = 0

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        if name not in self.ALLOWED:
            raise AssertionError(f"the mirror pass called {name}")
        return getattr(self.inner, name)


def test_a_pass_only_ever_reads_the_workspace(world: World) -> None:
    """Review NIT: no write, rename, create or delete is reachable; the tree is unchanged."""
    _ready(world)
    before = _snapshot(world.work)
    world.work_store = _ReadOnly(world.work_store.inner)  # type: ignore[assignment]
    counts = world.run()
    assert counts.get("root_failed", 0) == 0
    assert world.bindings(TEAM) == EXPECTED
    assert _snapshot(world.work) == before


def test_a_binding_no_pass_has_reconciled_since_is_not_unchanged(world: World) -> None:
    """Review M1: the flag never claims what no pass since the decision has checked."""
    _ready(world)
    world.run()
    with world.engine.begin() as connection:
        connection.execute(
            project_document_mirror_root_states.update()
            .where(project_document_mirror_root_states.c.drive_id == TEAM)
            .values(last_reconciled_at=world.clock.now - timedelta(days=1))
        )
    assert _binding(world, "V-1").unchanged_since_binding is False
