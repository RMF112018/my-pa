"""SYNTHETIC PDI-PUB v1.0.0 publication trees for the WP-PDI-1 tests.

Every value written here is synthetic: invented drives, ids, paths, names and
eTags under a made-up project. No byte comes from a real producer publication
(the real-fixture test reads the operator's staged copy at run time and commits
nothing).

`SyntheticProject` writes a registry, INDEX and ENRICHMENT generations and the
two current pointers under one project root inside a workspace directory, the
way the producer's publisher lays them out: immutable
`<KIND>/PUBLICATIONS/<id>/` folders, each with its envelope, a registry copy and
its artifacts, and a small `<KIND>/CURRENT/publication.json` pointer committed
last. Envelope counts are computed with the domain's own count functions, so a
test that wants a *wrong* count edits the bytes after the fact.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.contract import (
    ENRICHMENT_HEADER,
    INDEX_HEADER,
    EnrichmentRow,
    PublicationKind,
    enrichment_counts,
    publication_id,
    publication_prefix,
)

SYNTHETIC_ROOT: Final = "Synthetic/PDI/TST/DOCUMENT_INTELLIGENCE"
PROJECT_NUMBER: Final = "T000001"
FOLDER_CODE: Final = "TST"
SITE_URL: Final = "https://mosscm.sharepoint.com/sites/SyntheticProject"
#: Synthetic drive ids; Precon is not registered here (Team and Shared are required).
DRIVES: Final = {"Team": "b!synthetic-team-drive", "Shared": "b!synthetic-shared-drive"}
LIBRARY: Final = {"Team": "Synthetic Team Library", "Shared": "Synthetic Shared Library"}
PREFIX: Final = {"Team": "TST_Team", "Shared": "TST_Shared"}
KIND_DIR: Final = {PublicationKind.INDEX: "INDEX", PublicationKind.ENRICHMENT: "ENRICHMENT"}


@dataclass(frozen=True, slots=True)
class Item:
    """One synthetic INDEX record."""

    item_id: str
    path: str
    etag: str
    size: int = 100
    kind: str = "file"
    status: str = "LIVE"


@dataclass(frozen=True, slots=True)
class Enrichment:
    """One synthetic ENRICHMENT record (defaults make it `current_content`)."""

    item_id: str
    etag: str
    doc_type: str = "Submittal"
    confidence: str = "high"
    method: str = "content_llm"
    status: str = "enriched"
    version: str = "v3"
    keywords: str = "synthetic keyword"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tsv(header: Sequence[str], rows: Sequence[Sequence[str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode()


def _json(document: object) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()


class SyntheticProject:
    """A synthetic project root inside `workspace` (module docstring)."""

    def __init__(self, workspace: Path, project_id: str, *, revision: str = "1.0.0") -> None:
        self.workspace = workspace
        self.project_id = project_id
        self.root = workspace / SYNTHETIC_ROOT
        self.root.mkdir(parents=True, exist_ok=True)
        self.registry_bytes = _json(self.registry_document(revision))
        self.write("registry.json", self.registry_bytes)
        #: publication id -> {"tsv": {side: sha}, "manifest": sha, "live": {side: {id: etag}}}
        self.index_facts: dict[str, dict[str, object]] = {}

    def registry_document(self, revision: str) -> dict[str, object]:
        return {
            "contract": "pdi-registry-v1",
            "registry_revision": revision,
            "project_number": PROJECT_NUMBER,
            "folder_code": FOLDER_CODE,
            "my_pa_project_id": self.project_id,
            "project_name": "Synthetic Project",
            "source_project_name": "Synthetic Project",
            "aliases": ["Synthetic"],
            "workspace_id": "mcp",
            "project_root": SYNTHETIC_ROOT,
            "source_index": {"drive_id": "b!synthetic-index-drive", "folder_path": "Index"},
            "libraries": {
                side: {
                    "prefix": PREFIX[side],
                    "library": LIBRARY[side],
                    "site_url": SITE_URL,
                    "site_identifier": "synthetic-site",
                    "drive_id": DRIVES[side],
                    "tsv_filename": f"{PREFIX[side]}.tsv",
                    "delta_scope": "root",
                    "enrichment_filename": f"{PREFIX[side]}_enrichment.tsv",
                }
                for side in ("Team", "Shared")
            },
            "source_registry_version": "synthetic-1",
            "content_publication_enabled": False,
        }

    @property
    def registry_sha256(self) -> str:
        return _sha(self.registry_bytes)

    def write(self, relative: str, data: bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def read(self, relative: str) -> bytes:
        return (self.root / relative).read_bytes()

    # --- generations --------------------------------------------------------------

    def _generation(
        self,
        kind: PublicationKind,
        payloads: Mapping[str, tuple[bytes, int | None]],
        *,
        libraries: Mapping[str, Mapping[str, object]],
        dependencies: Sequence[str],
        observed: str,
        manifest_sha256: str | None,
        source_state: str = "verified_sharepoint_publication",
    ) -> str:
        artifacts = [
            {"name": name, "sha256": _sha(data), "bytes": len(data)}
            for name, (data, _) in sorted(payloads.items())
        ]
        identifier = publication_id(
            PROJECT_NUMBER, kind.value, self.registry_sha256, artifacts, list(dependencies)
        )
        prefix = publication_prefix(kind, identifier)
        for name, (data, _) in payloads.items():
            self.write(f"{prefix}/{name}", data)
        self.write(f"{prefix}/registry.json", self.registry_bytes)
        envelope = {
            "contract": "pdi-publication-v1",
            "kind": kind.value,
            "publication_id": identifier,
            "project_number": PROJECT_NUMBER,
            "folder_code": FOLDER_CODE,
            "my_pa_project_id": self.project_id,
            "registry_revision": json.loads(self.registry_bytes)["registry_revision"],
            "registry_sha256": self.registry_sha256,
            "created_utc": observed,
            "source_observed_utc": observed,
            "producer": {"name": "synthetic-producer", "version": "0", "run_reference": None},
            "source": {
                "state": source_state,
                "manifest_sha256": manifest_sha256,
                "last_sync_et": None,
                "observation_basis": "synthetic",
            },
            "coverage_state": "complete_snapshot",
            "libraries": libraries,
            "artifacts": [
                {
                    "name": name,
                    "path": f"{prefix}/{name}",
                    "bytes": len(data),
                    "sha256": _sha(data),
                    "rows": rows,
                }
                for name, (data, rows) in sorted(payloads.items())
            ],
            "dependencies": list(dependencies),
            "warnings": [],
            "coverage_notes": [],
        }
        self.write(f"{prefix}/publication.json", _json(envelope))
        return identifier

    def index(
        self,
        items: Mapping[str, Sequence[Item]],
        *,
        observed: str,
        changes: Sequence[Mapping[str, object]] | None = None,
    ) -> str:
        """Write one INDEX generation of `items` per side; returns its publication id."""
        payloads: dict[str, tuple[bytes, int | None]] = {}
        manifest_libraries: dict[str, object] = {}
        libraries: dict[str, object] = {}
        tsv_shas: dict[str, str] = {}
        live: dict[str, dict[str, str]] = {}
        for side in ("Team", "Shared"):
            rows = items.get(side, ())
            data = _tsv(
                INDEX_HEADER,
                [
                    (
                        PROJECT_NUMBER,
                        LIBRARY[side],
                        side,
                        SITE_URL,
                        row.path,
                        f"/{row.path}",
                        row.kind,
                        row.status,
                        row.item_id,
                        row.path.rsplit("/", 1)[-1],
                        f"{SITE_URL}/{row.item_id}",
                        row.etag,
                        "2026-12-01T00:00:00Z",
                        "Synthetic Person",
                        str(row.size),
                        "2026-11-01T00:00:00Z",
                        "2026-12-01T00:00:00Z",
                        "modified",
                    )
                    for row in rows
                ],
            )
            files = sum(1 for row in rows if row.kind == "file")
            counts = {
                "items": len(rows),
                "files": files,
                "folders": len(rows) - files,
                "non_live": sum(1 for row in rows if row.status != "LIVE"),
                "live_files": sum(1 for row in rows if row.kind == "file" and row.status == "LIVE"),
            }
            name = f"{PREFIX[side]}.tsv"
            payloads[name] = (data, len(rows))
            tsv_shas[side] = _sha(data)
            live[side] = {
                r.item_id: r.etag for r in rows if r.kind == "file" and r.status == "LIVE"
            }
            manifest_libraries[PREFIX[side]] = {
                "sha256": _sha(data),
                "tsv": name,
                "delta_scope": "root",
                "items": counts["items"],
                "files": counts["files"],
                "folders": counts["folders"],
            }
            libraries[side] = {
                "drive_id": DRIVES[side],
                "delta_scope": "root",
                "sync_state": "verified_success",
                "last_success_utc": observed,
                "item_index_sha256": _sha(data),
                "coverage_state": "complete_snapshot",
                "counts": counts,
            }
        manifest = _json(
            {"schema_version": 2, "project": PROJECT_NUMBER, "libraries": manifest_libraries}
        )
        payloads["manifest.json"] = (manifest, None)
        if changes is not None:
            payloads["changes-latest.json"] = (
                _json(
                    {
                        "schema_version": 2,
                        "file_changes": list(changes),
                        "folder_changes": [],
                    }
                ),
                len(changes),
            )
        identifier = self._generation(
            PublicationKind.INDEX,
            payloads,
            libraries=libraries,  # type: ignore[arg-type]
            dependencies=(),
            observed=observed,
            manifest_sha256=_sha(manifest),
        )
        self.index_facts[identifier] = {"tsv": tsv_shas, "manifest": _sha(manifest), "live": live}
        return identifier

    def enrichment(
        self,
        rows: Mapping[str, Sequence[Enrichment]],
        *,
        dependency: str,
        observed: str,
        counts_override: Mapping[str, Mapping[str, int]] | None = None,
    ) -> str:
        """Write one ENRICHMENT generation against INDEX `dependency`; returns its id."""
        facts = self.index_facts[dependency]
        tsv_shas: Mapping[str, str] = facts["tsv"]  # type: ignore[assignment]
        live: Mapping[str, Mapping[str, str]] = facts["live"]  # type: ignore[assignment]
        payloads: dict[str, tuple[bytes, int | None]] = {}
        libraries: dict[str, object] = {}
        for side in ("Team", "Shared"):
            side_rows = rows.get(side, ())
            data = _tsv(
                ENRICHMENT_HEADER,
                [
                    (
                        row.item_id,
                        row.etag,
                        row.doc_type,
                        "03 30 00",
                        "Synthetic Vendor",
                        row.keywords,
                        "A synthetic summary.",
                        row.confidence,
                        row.method,
                        row.status,
                        "2026-12-01T00:00:00Z",
                        row.version,
                    )
                    for row in side_rows
                ],
            )
            parsed = [
                EnrichmentRow(
                    side=side,
                    drive_id=DRIVES[side],
                    row_no=number,
                    item_id=row.item_id,
                    source_etag=row.etag,
                    doc_type=row.doc_type,
                    csi_division="03 30 00",
                    vendor="Synthetic Vendor",
                    keywords=row.keywords,
                    summary="A synthetic summary.",
                    confidence=row.confidence,
                    classification_method=row.method,
                    enrichment_status=row.status,
                    enriched_utc="2026-12-01T00:00:00Z",
                    enrichment_version=row.version,
                )
                for number, row in enumerate(side_rows, start=1)
            ]
            _, counts = enrichment_counts(parsed, live[side])
            if counts_override and side in counts_override:
                counts = dict(counts_override[side])
            payloads[f"{PREFIX[side]}_enrichment.tsv"] = (data, len(side_rows))
            libraries[side] = {
                "drive_id": DRIVES[side],
                "delta_scope": "root",
                "sync_state": "verified_success",
                "last_success_utc": observed,
                "item_index_sha256": tsv_shas[side],
                "coverage_state": "complete_snapshot",
                "counts": counts,
            }
        return self._generation(
            PublicationKind.ENRICHMENT,
            payloads,
            libraries=libraries,  # type: ignore[arg-type]
            dependencies=(dependency,),
            observed=observed,
            manifest_sha256=facts["manifest"],  # type: ignore[arg-type]
        )

    # --- pointers -------------------------------------------------------------------

    def pointer_bytes(
        self, kind: PublicationKind, identifier: str, *, committed: str, previous: str | None
    ) -> bytes:
        prefix = publication_prefix(kind, identifier)
        envelope = self.read(f"{prefix}/publication.json")
        observed = json.loads(envelope)["source_observed_utc"]
        return _json(
            {
                "contract": "pdi-current-pointer-v1",
                "kind": kind.value,
                "project_number": PROJECT_NUMBER,
                "folder_code": FOLDER_CODE,
                "my_pa_project_id": self.project_id,
                "publication_id": identifier,
                "publication_path": f"{prefix}/publication.json",
                "publication_sha256": _sha(envelope),
                "committed_utc": committed,
                "source_observed_utc": observed,
                "previous_publication_id": previous,
            }
        )

    def point(
        self,
        kind: PublicationKind,
        identifier: str,
        *,
        committed: str = "2026-12-02T00:00:00Z",
        previous: str | None = None,
    ) -> None:
        """Commit `kind`'s current pointer to `identifier` (the producer's last write)."""
        self.write(
            f"{KIND_DIR[kind]}/CURRENT/publication.json",
            self.pointer_bytes(kind, identifier, committed=committed, previous=previous),
        )

    def pointer_path(self, kind: PublicationKind) -> Path:
        return self.root / KIND_DIR[kind] / "CURRENT" / "publication.json"

    def generation_dir(self, kind: PublicationKind, identifier: str) -> Path:
        return self.root / publication_prefix(kind, identifier)


def two_libraries(team: Sequence[Item], shared: Sequence[Item] = ()) -> dict[str, Sequence[Item]]:
    return {"Team": team, "Shared": shared}
