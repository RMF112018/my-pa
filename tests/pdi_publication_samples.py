"""SYNTHETIC PDI-PUB v1.0.0 publication trees for the WP-PDI-1 and WP-PDI-2 tests.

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

CONTENT (WP-PDI-2): `content_object` writes one immutable object folder
(`CONTENT/LIBRARIES/<side>/<item-segment>/<version_key>/`) with its metadata,
a deterministic gzip of its passages and an optional classification, keyed by
the domain's `content.version_key` / `content.payload_sha256` (themselves
proven equal to the PDI-PUB package formulas by the unit tests); `content`
writes one `CONTENT/PUBLICATIONS/<cnt_>/` generation (delta, envelope, registry
copy) and `point(CONTENT, ...)` commits `CONTENT/manifest.json`. Every passage
text, item id, eTag and hash is synthetic.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents import content as content_domain
from my_pa.domain.project_documents.consumer_interpretation import content_object_dir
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
KIND_DIR: Final = {
    PublicationKind.INDEX: "INDEX",
    PublicationKind.ENRICHMENT: "ENRICHMENT",
    PublicationKind.CONTENT: "CONTENT",
}
#: Each kind's current pointer, relative to the project root.
POINTER: Final = {
    PublicationKind.INDEX: "INDEX/CURRENT/publication.json",
    PublicationKind.ENRICHMENT: "ENRICHMENT/CURRENT/publication.json",
    PublicationKind.CONTENT: "CONTENT/manifest.json",
}


@dataclass(frozen=True, slots=True)
class Item:
    """One synthetic INDEX record."""

    item_id: str
    path: str
    etag: str
    size: int = 100
    kind: str = "file"
    status: str = "LIVE"
    #: The published `last_modified_utc` (WP-PDI-3 time-filter tests vary it).
    modified: str = "2026-12-01T00:00:00Z"
    #: The published webUrl; `None` is `{SITE_URL}/{item_id}`.
    url: str | None = None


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


@dataclass(frozen=True, slots=True)
class ContentObject:
    """One synthetic content object as written: what a delta row and an envelope need."""

    side: str
    item_id: str
    etag: str
    source_sha256: str
    version_key: str
    drive_id: str
    directory: str
    #: logical name -> (bytes, sha256, rows)
    files: Mapping[str, tuple[int, str, int | None]]

    @property
    def metadata_path(self) -> str:
        return f"CONTENT/{self.directory}/metadata.json"

    @property
    def metadata_sha256(self) -> str:
        return self.files[f"{self.directory}/metadata.json"][1]

    def upsert(self) -> dict[str, object]:
        return {
            "operation": "upsert",
            "library": self.side,
            "drive_id": self.drive_id,
            "item_id": self.item_id,
            "source_etag": self.etag,
            "metadata_path": self.metadata_path,
            "metadata_sha256": self.metadata_sha256,
            "reason": None,
        }

    def invalidate(self, reason: str = "synthetic re-extraction") -> dict[str, object]:
        return {**self.upsert(), "operation": "invalidate", "reason": reason}


def invalidate_version(side: str, item_id: str, etag: str, reason: str) -> dict[str, object]:
    """A whole-source-version invalidation row (no object named)."""
    return {
        "operation": "invalidate",
        "library": side,
        "drive_id": DRIVES[side],
        "item_id": item_id,
        "source_etag": etag,
        "metadata_path": None,
        "metadata_sha256": None,
        "reason": reason,
    }


def deterministic_gzip(data: bytes) -> bytes:
    """A single-member gzip with `mtime` 0 (what the producer writes)."""
    return gzip.compress(data, compresslevel=9, mtime=0)


def jsonl(records: Sequence[object]) -> bytes:
    return b"".join(
        json.dumps(r, sort_keys=True, ensure_ascii=False).encode() + b"\n" for r in records
    )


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

    project_number: str = PROJECT_NUMBER
    folder_code: str = FOLDER_CODE
    drives: Mapping[str, str] = DRIVES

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
                        row.url or f"{SITE_URL}/{row.item_id}",
                        row.etag,
                        row.modified,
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

    # --- content -------------------------------------------------------------------

    def source_sha(self, item_id: str, etag: str) -> str:
        """A synthetic, deterministic source SHA-256 for one exact source version."""
        return _sha(f"synthetic-source:{item_id}:{etag}".encode())

    def content_object(
        self,
        side: str,
        item_id: str,
        etag: str,
        passages: Sequence[tuple[str, str]] = (("p1", "Synthetic passage one."),),
        *,
        source_sha256: str | None = None,
        profile: str = "synthetic-profile",
        extractor: str = "synthetic-extractor-1",
        coverage: str = "complete_for_profile",
        method: str = "text_layer",
        classification: Mapping[str, object] | None = None,
        passages_bytes: bytes | None = None,
        passage_records: Sequence[Mapping[str, object]] | None = None,
        metadata_override: Mapping[str, object] | None = None,
    ) -> ContentObject:
        """Write one immutable object folder; returns what rows and envelopes need.

        `passages_bytes` replaces the gzip stream as written (a bad-gzip test);
        `passage_records` replaces the JSONL records; `metadata_override` edits
        metadata fields *after* the identity is computed (a mismatch test).
        """
        source = source_sha256 or self.source_sha(item_id, etag)
        records = (
            list(passage_records)
            if passage_records is not None
            else [
                {
                    "drive_id": self.drives[side],
                    "item_id": item_id,
                    "source_etag": etag,
                    "source_sha256": source,
                    "locator": locator,
                    "text": text,
                    "extractor_version": extractor,
                    "extraction_method": method,
                    "coverage": coverage,
                }
                for locator, text in passages
            ]
        )
        stream = (
            passages_bytes if passages_bytes is not None else deterministic_gzip(jsonl(records))
        )
        payload: dict[str, tuple[bytes, int | None]] = {
            content_domain.PASSAGES: (stream, len(records))
        }
        if classification is not None:
            document = {
                "contract": "pdi-classification-v1",
                "drive_id": self.drives[side],
                "item_id": item_id,
                "source_etag": etag,
                "source_sha256": source,
                "primary_role": "Submittal",
                "secondary_roles": [],
                "primary_evidence": [],
                "classification_method": "path_fallback",
                "confidence": None,
                "summary": "A synthetic classification.",
                "observations": [],
                "model_version": None,
                "prompt_version": None,
                **classification,
            }
            payload[content_domain.CLASSIFICATION] = (_json(document), None)
        payload_sha = content_domain.payload_sha256(
            [
                {"name": name, "sha256": _sha(data), "bytes": len(data)}
                for name, (data, _) in payload.items()
            ]
        )
        key = content_domain.version_key(
            project_number=self.project_number,
            drive_id=self.drives[side],
            item_id=item_id,
            source_etag=etag,
            source_sha256=source,
            extraction_profile=profile,
            extractor_version=extractor,
            payload_sha256=payload_sha,
        )
        directory = content_object_dir(side, item_id, key)
        metadata = {
            "contract": "pdi-content-object-v1",
            "project_number": self.project_number,
            "folder_code": self.folder_code,
            "my_pa_project_id": self.project_id,
            "library": side,
            "drive_id": self.drives[side],
            "item_id": item_id,
            "source_etag": etag,
            "source_sha256": source,
            "version_key": key,
            "source_verified_utc": "2026-12-01T00:00:00Z",
            "source_web_url": None,
            "extraction_profile": profile,
            "extractor_version": extractor,
            "coverage": coverage,
            "inspected_units": len(records),
            "total_units": len(records),
            "gaps": [],
            "payload_sha256": payload_sha,
            "artifacts": [
                {
                    "name": name,
                    "path": f"CONTENT/{directory}/{name}",
                    "bytes": len(data),
                    "sha256": _sha(data),
                    "rows": rows,
                }
                for name, (data, rows) in sorted(payload.items())
            ],
            "model_version": None,
            "prompt_version": None,
            **(metadata_override or {}),
        }
        payload[content_domain.METADATA] = (_json(metadata), None)
        files: dict[str, tuple[int, str, int | None]] = {}
        for name, (data, rows) in payload.items():
            self.write(f"CONTENT/{directory}/{name}", data)
            files[f"{directory}/{name}"] = (len(data), _sha(data), rows)
        return ContentObject(side, item_id, etag, source, key, self.drives[side], directory, files)

    def content(
        self,
        rows: Sequence[Mapping[str, object]],
        objects: Sequence[ContentObject] = (),
        *,
        index: str,
        predecessor: str | None = None,
        observed: str = "2026-12-03T00:00:00Z",
        delta_bytes: bytes | None = None,
        extra_artifacts: Sequence[Mapping[str, object]] = (),
        libraries: Sequence[str] | None = None,
    ) -> str:
        """Write one CONTENT generation over capture INDEX `index`; returns its id.

        `libraries` replaces the envelope's library sides (a scope-mismatch test).

        `objects` are the object folders this generation introduces (their
        artifacts are bound by the envelope); a row may also name an object an
        earlier generation introduced.
        """
        delta = delta_bytes if delta_bytes is not None else jsonl(list(rows))
        facts = self.index_facts[index]
        tsv_shas: Mapping[str, str] = facts["tsv"]  # type: ignore[assignment]
        artifacts: list[dict[str, object]] = [
            {
                "name": "content-delta.jsonl",
                "path": None,
                "bytes": len(delta),
                "sha256": _sha(delta),
                "rows": len(rows),
            }
        ]
        for found in objects:
            for name, (size, digest, count) in sorted(found.files.items()):
                artifacts.append(
                    {
                        "name": f"LIBRARIES/{name.removeprefix('LIBRARIES/')}",
                        "path": f"CONTENT/{name}",
                        "bytes": size,
                        "sha256": digest,
                        "rows": count,
                    }
                )
        artifacts.extend(dict(extra) for extra in extra_artifacts)
        dependencies = [index] + ([predecessor] if predecessor else [])
        identifier = publication_id(
            self.project_number,
            "content",
            self.registry_sha256,
            artifacts,
            dependencies,
        )
        prefix = publication_prefix(PublicationKind.CONTENT, identifier)
        artifacts[0]["path"] = f"{prefix}/content-delta.jsonl"
        self.write(f"{prefix}/content-delta.jsonl", delta)
        self.write(f"{prefix}/registry.json", self.registry_bytes)
        sides = sorted({str(row["library"]) for row in rows} | {o.side for o in objects}) or [
            "Team"
        ]
        if libraries is not None:
            sides = sorted(libraries)
        per_side = {side: sum(1 for row in rows if row["library"] == side) for side in sides}
        scopes = json.loads(self.registry_bytes)["libraries"]
        envelope = {
            "contract": "pdi-publication-v1",
            "kind": "content",
            "publication_id": identifier,
            "project_number": self.project_number,
            "folder_code": self.folder_code,
            "my_pa_project_id": self.project_id,
            "registry_revision": json.loads(self.registry_bytes)["registry_revision"],
            "registry_sha256": self.registry_sha256,
            "created_utc": observed,
            "source_observed_utc": observed,
            "producer": {"name": "synthetic-producer", "version": "0", "run_reference": None},
            "source": {
                "state": "verified_sharepoint_publication",
                "manifest_sha256": facts["manifest"],
                "last_sync_et": None,
                "observation_basis": "synthetic",
            },
            "coverage_state": "incremental_delta",
            "libraries": {
                side: {
                    "drive_id": self.drives[side],
                    "delta_scope": scopes[side]["delta_scope"],
                    "sync_state": "verified_success",
                    "last_success_utc": observed,
                    "item_index_sha256": tsv_shas[side],
                    "coverage_state": "incremental_delta",
                    "counts": {"rows": per_side[side]},
                }
                for side in sides
            },
            "artifacts": sorted(artifacts, key=lambda a: str(a["name"])),
            # Sorted, so the predecessor (`cnt_`) precedes the capture INDEX (`idx_`).
            "dependencies": sorted(dependencies),
            "warnings": [],
            "coverage_notes": [],
        }
        self.write(f"{prefix}/publication.json", _json(envelope))
        return identifier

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
                "project_number": self.project_number,
                "folder_code": self.folder_code,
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
            POINTER[kind],
            self.pointer_bytes(kind, identifier, committed=committed, previous=previous),
        )

    def pointer_path(self, kind: PublicationKind) -> Path:
        return self.root / POINTER[kind]

    def generation_dir(self, kind: PublicationKind, identifier: str) -> Path:
        return self.root / publication_prefix(kind, identifier)


def two_libraries(team: Sequence[Item], shared: Sequence[Item] = ()) -> dict[str, Sequence[Item]]:
    return {"Team": team, "Shared": shared}


class StagedProject(SyntheticProject):
    """An existing (copied) project root: its own registry, INDEX generations read back.

    Used by the opt-in real-fixture test to write SYNTHETIC CONTENT generations
    into a temporary copy of the operator's staged folder. Nothing is written
    outside `root`; the caller passes a temporary copy, never the staged source.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.workspace = root
        self.registry_bytes = (root / "registry.json").read_bytes()
        registry = json.loads(self.registry_bytes)
        self.project_id = registry["my_pa_project_id"]
        self.project_number = registry["project_number"]
        self.folder_code = registry["folder_code"]
        self.drives = {side: lib["drive_id"] for side, lib in registry["libraries"].items()}
        self.index_facts = {}

    def read_index(self, identifier: str) -> None:
        """Record an existing INDEX generation's digests (for CONTENT envelopes)."""
        envelope = json.loads(self.read(f"INDEX/PUBLICATIONS/{identifier}/publication.json"))
        self.index_facts[identifier] = {
            "tsv": {side: lib["item_index_sha256"] for side, lib in envelope["libraries"].items()},
            "manifest": envelope["source"]["manifest_sha256"],
            "live": {},
        }
