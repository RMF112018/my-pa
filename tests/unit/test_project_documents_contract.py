"""WP-PDI-1: the PDI-PUB v1.0.0 consumer contract checks (PDI-PLAT-02), no database.

Input and identity (platform spec section 13): the deterministic id, the
registry, pointer and envelope schemas and bindings, the allowlist, the exact
TSV headers and quoting, logical rows, counts and library scope, and the
enrichment precedence. Every publication here is SYNTHETIC.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.domain.project_documents import contract
from my_pa.domain.project_documents.contract import (
    ContractError,
    ContractFailure,
    EnrichmentCategory,
    EnrichmentRow,
    PublicationKind,
)
from tests.pdi_publication_samples import (
    DRIVES,
    Enrichment,
    Item,
    SyntheticProject,
    two_libraries,
)

INDEX: Final = PublicationKind.INDEX
ENRICHMENT: Final = PublicationKind.ENRICHMENT
PROJECT_ID: Final = "prj_0123456789abcdef"
TEAM: Final = (
    Item("T-folder", "Team", "e-f", kind="folder"),
    Item("T-1", "Team/A.pdf", "e-1"),
    Item("T-2", "Team/B.pdf", "e-2"),
)
SHARED: Final = (Item("S-1", "Shared/C.pdf", "e-s1"),)


@pytest.fixture
def project(tmp_path: Path) -> SyntheticProject:
    return SyntheticProject(tmp_path, PROJECT_ID)


def _code(call: Callable[[], object]) -> ContractFailure:
    with pytest.raises(ContractError) as raised:
        call()
    return raised.value.code


def _registry(project: SyntheticProject) -> contract.Registry:
    return contract.registry(project.registry_bytes)


def _envelope_document(project: SyntheticProject, kind: PublicationKind, pid: str) -> Any:  # noqa: ANN401
    return json.loads(project.read(f"{contract.publication_prefix(kind, pid)}/publication.json"))


def _envelope(
    project: SyntheticProject,
    kind: PublicationKind,
    document: Any,  # noqa: ANN401
    *,
    expected: str | None = None,
) -> contract.Envelope:
    return contract.envelope(
        json.dumps(document).encode(),
        kind,
        _registry(project),
        project.registry_sha256,
        expected_publication_id=expected or document["publication_id"],
    )


# --- identity ----------------------------------------------------------------------


def test_the_publication_id_matches_the_reference_builder_vector() -> None:
    # Computed with the contract package's `tools/build_and_validate.publication_id`:
    # names sort by code point, non-ASCII stays unescaped, dependencies sort.
    identifier = contract.publication_id(
        "T000001",
        "enrichment",
        "a" * 64,
        [
            {"name": "b.tsv", "sha256": "1" * 64, "bytes": 3},
            {"name": "a \u2013 \u00e9.tsv", "sha256": "2" * 64, "bytes": 5, "path": "x"},
        ],
        ["idx_" + "d" * 64, "idx_" + "c" * 64],
    )
    assert identifier == "enr_a89f3dbfd11a948826af0525db2aa9d45ab88f0d93e4742b667bab5728dcdbba"


def test_strict_json_refuses_duplicate_keys_and_non_finite_numbers() -> None:
    assert _code(lambda: contract.load_json(b'{"a": 1, "a": 2}')) is ContractFailure.JSON_INVALID
    assert _code(lambda: contract.load_json(b'{"a": NaN}')) is ContractFailure.JSON_INVALID
    assert _code(lambda: contract.load_json(b"\xff")) is ContractFailure.JSON_INVALID
    assert contract.load_json("﻿{}".encode()) == {}


# --- registry ----------------------------------------------------------------------


def test_a_synthetic_registry_validates(project: SyntheticProject) -> None:
    registry = _registry(project)
    assert registry.my_pa_project_id == PROJECT_ID
    assert {side: lib.drive_id for side, lib in registry.libraries.items()} == DRIVES


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["libraries"].pop("Team"),
        lambda d: d.update(extra=1),
        lambda d: d.update(workspace_id="other"),
        lambda d: d.update(content_publication_enabled=True),
        lambda d: d.update(project_root="../escape"),
        lambda d: d["libraries"]["Shared"].update(drive_id=DRIVES["Team"]),
        lambda d: d["libraries"]["Team"].update(delta_scope="folder"),
        lambda d: d["libraries"]["Team"].update(tsv_filename="../x.tsv"),
        lambda d: d.update(my_pa_project_id="prj_x"),
    ],
    ids=[
        "missing_required_side",
        "unknown_key",
        "foreign_workspace",
        "content_enabled",
        "escaping_root",
        "shared_drive",
        "folder_scope_without_folder",
        "path_filename",
        "bad_project_id",
    ],
)
def test_a_registry_outside_its_schema_is_invalid(
    project: SyntheticProject, mutate: Callable[[Any], object]
) -> None:
    document = project.registry_document("1.0.0")
    mutate(document)
    assert (
        _code(lambda: contract.registry(json.dumps(document).encode()))
        is ContractFailure.REGISTRY_INVALID
    )


# --- pointer -----------------------------------------------------------------------


def _pointer_document(project: SyntheticProject) -> tuple[str, Any]:
    pid = project.index(two_libraries(TEAM, SHARED), observed="2026-12-01T00:00:00Z")
    raw = project.pointer_bytes(INDEX, pid, committed="2026-12-02T00:00:00Z", previous=None)
    return pid, json.loads(raw)


def test_a_pointer_binds_its_kind_project_and_exact_path(project: SyntheticProject) -> None:
    pid, document = _pointer_document(project)
    pointer = contract.pointer(json.dumps(document).encode(), INDEX, _registry(project))
    assert pointer.publication_id == pid
    assert pointer.publication_path == f"INDEX/PUBLICATIONS/{pid}/publication.json"


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda d: d.update(kind="enrichment"), ContractFailure.IDENTITY_MISMATCH),
        (
            lambda d: d.update(my_pa_project_id="prj_ffffffffffffffff"),
            ContractFailure.IDENTITY_MISMATCH,
        ),
        (lambda d: d.update(project_number="T999999"), ContractFailure.IDENTITY_MISMATCH),
        (
            lambda d: d.update(publication_path="INDEX/PUBLICATIONS/../x/publication.json"),
            ContractFailure.POINTER_INVALID,
        ),
        (lambda d: d.update(publication_id="enr_" + "0" * 64), ContractFailure.IDENTITY_MISMATCH),
        (lambda d: d.update(committed_utc="2026-12-02 00:00:00"), ContractFailure.POINTER_INVALID),
        (lambda d: d.update(extra=True), ContractFailure.POINTER_INVALID),
        (lambda d: d.update(contract="pdi-current-pointer-v2"), ContractFailure.POINTER_INVALID),
    ],
    ids=[
        "other_kind",
        "other_project",
        "other_number",
        "path_escape",
        "id_of_other_kind",
        "not_utc",
        "unknown_key",
        "other_contract",
    ],
)
def test_a_pointer_outside_its_binding_is_refused(
    project: SyntheticProject, mutate: Callable[[Any], object], code: ContractFailure
) -> None:
    _, document = _pointer_document(project)
    mutate(document)
    registry = _registry(project)
    assert _code(lambda: contract.pointer(json.dumps(document).encode(), INDEX, registry)) is code


# --- envelope ----------------------------------------------------------------------


def test_a_synthetic_index_and_enrichment_envelope_validate(project: SyntheticProject) -> None:
    pid = project.index(two_libraries(TEAM, SHARED), observed="2026-12-01T00:00:00Z")
    eid = project.enrichment(
        {"Team": (Enrichment("T-1", "e-1"),)}, dependency=pid, observed="2026-12-01T00:00:00Z"
    )
    index = _envelope(project, INDEX, _envelope_document(project, INDEX, pid))
    enrichment = _envelope(project, ENRICHMENT, _envelope_document(project, ENRICHMENT, eid))
    assert index.publication_id == pid
    assert enrichment.dependencies == (pid,)


def _with_artifact(project: SyntheticProject, document: Any, **artifact: object) -> Any:  # noqa: ANN401
    """`document` plus one artifact, re-identified so only the added artifact is wrong."""
    prefix = contract.publication_prefix(INDEX, document["publication_id"])
    entry = {"bytes": 1, "sha256": "0" * 64, "rows": None} | artifact
    entry.setdefault("path", f"{prefix}/{entry['name']}")
    document["artifacts"].append(entry)
    return _reidentified(project, document)


def _reidentified(project: SyntheticProject, document: Any) -> Any:  # noqa: ANN401
    pid = contract.publication_id(
        document["project_number"],
        document["kind"],
        project.registry_sha256,
        document["artifacts"],
        document["dependencies"],
    )
    kind = PublicationKind(document["kind"])
    old = contract.publication_prefix(kind, document["publication_id"])
    new = contract.publication_prefix(kind, pid)
    for entry in document["artifacts"]:
        entry["path"] = entry["path"].replace(old, new)
    document["publication_id"] = pid
    return document


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (
            lambda p, d: _with_artifact(p, d, name="secrets.txt"),
            ContractFailure.ARTIFACT_UNKNOWN,
        ),
        (
            lambda p, d: _with_artifact(
                p, d, name="changes-latest.json", path="changes-latest.json"
            ),
            ContractFailure.ARTIFACT_UNSAFE,
        ),
        (
            lambda p, d: _with_artifact(p, d, name="../changes-latest.json"),
            ContractFailure.ARTIFACT_UNSAFE,
        ),
        (
            lambda p, d: _with_artifact(p, d, name="registry.json"),
            ContractFailure.ARTIFACT_UNSAFE,
        ),
        (
            lambda p, d: _reidentified(
                p, d | {"artifacts": [a for a in d["artifacts"] if a["name"] != "manifest.json"]}
            ),
            ContractFailure.ARTIFACT_MISSING_REQUIRED,
        ),
        (
            lambda p, d: d["source"].update(state="failed"),
            ContractFailure.SOURCE_STATE_INELIGIBLE,
        ),
        (
            lambda p, d: d.update(coverage_state="partial_snapshot"),
            ContractFailure.COVERAGE_UNSUPPORTED,
        ),
        (
            lambda p, d: d["libraries"]["Team"].update(drive_id="b!another-drive"),
            ContractFailure.LIBRARY_SCOPE_MISMATCH,
        ),
        (
            lambda p, d: d["libraries"].pop("Shared") and None,
            ContractFailure.LIBRARY_SCOPE_MISMATCH,
        ),
        (
            lambda p, d: d.update(registry_sha256="f" * 64),
            ContractFailure.REGISTRY_MISMATCH,
        ),
        (
            lambda p, d: d.update(registry_revision="9.9.9"),
            ContractFailure.REGISTRY_MISMATCH,
        ),
        (
            lambda p, d: d["artifacts"][0].update(sha256="e" * 64),
            ContractFailure.PUBLICATION_ID_MISMATCH,
        ),
        (
            lambda p, d: _reidentified(p, d | {"dependencies": ["idx_" + "a" * 64]}),
            ContractFailure.DEPENDENCY_INVALID,
        ),
        (
            lambda p, d: d.update(my_pa_project_id="prj_ffffffffffffffff"),
            ContractFailure.IDENTITY_MISMATCH,
        ),
        (lambda p, d: d.update(kind="enrichment"), ContractFailure.IDENTITY_MISMATCH),
        (
            lambda p, d: d["libraries"]["Team"]["counts"].update(bogus=1),
            ContractFailure.ENVELOPE_INVALID,
        ),
    ],
    ids=[
        "unknown_artifact",
        "artifact_outside_generation",
        "artifact_name_escape",
        "artifact_named_registry",
        "missing_manifest",
        "ineligible_source",
        "partial_coverage",
        "wrong_drive",
        "missing_library",
        "wrong_registry_digest",
        "wrong_registry_revision",
        "id_not_recomputed",
        "index_with_dependency",
        "other_project",
        "other_kind",
        "unknown_count",
    ],
)
def test_an_index_envelope_outside_the_contract_is_refused(
    project: SyntheticProject,
    mutate: Callable[[SyntheticProject, Any], object],
    code: ContractFailure,
) -> None:
    pid = project.index(two_libraries(TEAM, SHARED), observed="2026-12-01T00:00:00Z")
    document = _envelope_document(project, INDEX, pid)
    mutated = mutate(project, document)
    final = mutated if isinstance(mutated, dict) else document
    assert _code(lambda: _envelope(project, INDEX, final)) is code


def test_an_envelope_for_another_publication_id_is_refused(project: SyntheticProject) -> None:
    pid = project.index(two_libraries(TEAM, SHARED), observed="2026-12-01T00:00:00Z")
    document = _envelope_document(project, INDEX, pid)
    assert (
        _code(lambda: _envelope(project, INDEX, document, expected="idx_" + "0" * 64))
        is ContractFailure.IDENTITY_MISMATCH
    )


def test_an_enrichment_needs_exactly_one_index_dependency(project: SyntheticProject) -> None:
    pid = project.index(two_libraries(TEAM, SHARED), observed="2026-12-01T00:00:00Z")
    eid = project.enrichment({}, dependency=pid, observed="2026-12-01T00:00:00Z")
    document = _envelope_document(project, ENRICHMENT, eid)
    document["dependencies"] = []
    _reidentified(project, document)
    assert (
        _code(lambda: _envelope(project, ENRICHMENT, document))
        is ContractFailure.DEPENDENCY_INVALID
    )


# --- TSVs --------------------------------------------------------------------------


def _index_tsv(project: SyntheticProject, pid: str, side: str = "Team") -> tuple[bytes, Any]:
    prefix = contract.publication_prefix(INDEX, pid)
    manifest = json.loads(project.read(f"{prefix}/manifest.json"))
    registry = _registry(project)
    scope = registry.libraries[side]
    return project.read(f"{prefix}/{scope.tsv_filename}"), manifest["libraries"][scope.prefix]


def _rows(project: SyntheticProject, data: bytes, entry: Any, side: str = "Team") -> Any:  # noqa: ANN401
    registry = _registry(project)
    entry = dict(entry) | {"sha256": contract.sha256_hex(data)}
    return contract.index_rows(data, registry.libraries[side], registry.project_number, entry)


def test_index_rows_count_items_files_folders_and_live_files(project: SyntheticProject) -> None:
    pid = project.index(
        two_libraries((*TEAM, Item("T-3", "Team/D.pdf", "e-3", status="DELETED"))),
        observed="2026-12-01T00:00:00Z",
    )
    data, entry = _index_tsv(project, pid)
    inventory = _rows(project, data, entry)
    assert dict(inventory.counts) == {
        "items": 4,
        "files": 3,
        "folders": 1,
        "non_live": 1,
        "live_files": 2,
    }
    assert inventory.live_files() == {"T-1": "e-1", "T-2": "e-2"}


def test_a_bom_and_a_quoted_tab_and_newline_are_one_logical_row(project: SyntheticProject) -> None:
    pid = project.index(
        two_libraries((Item("T-1", "Team/A\tB\nC.pdf", "e-1"),)), observed="2026-12-01T00:00:00Z"
    )
    data, entry = _index_tsv(project, pid)
    inventory = _rows(project, "﻿".encode() + data, entry)
    assert [row.tree_path for row in inventory.rows] == ["Team/A\tB\nC.pdf"]


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda b: b.replace(b"etag_or_version", b"etag", 1), ContractFailure.HEADER_INVALID),
        (
            lambda b: b.replace(b"project\tlibrary", b"library\tproject", 1),
            ContractFailure.HEADER_INVALID,
        ),
        (lambda b: b + b"only\tthree\tfields\n", ContractFailure.TSV_MALFORMED),
        (lambda b: b.replace(b"Team/A.pdf", b"Team/\xff.pdf"), ContractFailure.TSV_MALFORMED),
        (
            lambda b: b.replace(b"\tTeam/A.pdf\t", b'\t"Team/A.pdf\t', 1),
            ContractFailure.TSV_MALFORMED,
        ),
        (lambda b: b.replace(b"\tTeam\t", b"\tShared\t"), ContractFailure.SCOPE_MISMATCH),
        (lambda b: b.replace(b"\tT-2\t", b"\tT-1\t"), ContractFailure.DUPLICATE_IDENTITY),
        (lambda b: b.replace(b"\tT-2\t", b"\t \t"), ContractFailure.DUPLICATE_IDENTITY),
        (
            lambda b: b.replace(b"\tTeam/B.pdf\t", b"\tTeam/../B.pdf\t", 1),
            ContractFailure.UNSAFE_INDEX_PATH,
        ),
        (
            lambda b: b.replace(b"\tTeam/B.pdf\t", b"\t/Team/B.pdf\t", 1),
            ContractFailure.UNSAFE_INDEX_PATH,
        ),
        (lambda b: b.replace(b"\tfile\t", b"\tlink\t", 1), ContractFailure.SCOPE_MISMATCH),
    ],
    ids=[
        "renamed_column",
        "reordered_columns",
        "ragged_row",
        "invalid_utf8",
        "unterminated_quote",
        "other_side",
        "duplicate_id",
        "blank_id",
        "dotdot_path",
        "rooted_path",
        "unknown_item_type",
    ],
)
def test_an_index_tsv_outside_the_contract_is_refused(
    project: SyntheticProject, mutate: Callable[[bytes], bytes], code: ContractFailure
) -> None:
    pid = project.index(two_libraries(TEAM), observed="2026-12-01T00:00:00Z")
    data, entry = _index_tsv(project, pid)
    assert _code(lambda: _rows(project, mutate(data), entry)) is code


def test_the_manifest_binds_the_tsv_digest_and_its_counts(project: SyntheticProject) -> None:
    pid = project.index(two_libraries(TEAM), observed="2026-12-01T00:00:00Z")
    data, entry = _index_tsv(project, pid)
    registry = _registry(project)
    scope = registry.libraries["Team"]
    assert (
        _code(
            lambda: contract.index_rows(data + b"", scope, "T000001", entry | {"sha256": "0" * 64})
        )
        is ContractFailure.MANIFEST_MISMATCH
    )
    assert (
        _code(lambda: contract.index_rows(data, scope, "T000001", entry | {"files": 99}))
        is ContractFailure.COUNT_MISMATCH
    )
    assert (
        _code(lambda: contract.index_rows(data, scope, "T999999", entry))
        is ContractFailure.SCOPE_MISMATCH
    )


def test_a_folder_scoped_library_refuses_a_row_outside_its_folder(
    project: SyntheticProject,
) -> None:
    pid = project.index(two_libraries(TEAM), observed="2026-12-01T00:00:00Z")
    data, entry = _index_tsv(project, pid)
    team = _registry(project).libraries["Team"]
    scoped = contract.LibraryScope(
        side=team.side,
        prefix=team.prefix,
        library=team.library,
        site_url=team.site_url,
        drive_id=team.drive_id,
        tsv_filename=team.tsv_filename,
        enrichment_filename=team.enrichment_filename,
        delta_scope="folder",
        folder_path="Elsewhere",
    )
    assert (
        _code(
            lambda: contract.index_rows(data, scoped, "T000001", entry | {"delta_scope": "folder"})
        )
        is ContractFailure.SCOPE_MISMATCH
    )


def test_change_artifacts_count_logical_records() -> None:
    latest = json.dumps(
        {"schema_version": 2, "file_changes": [{}, {}], "folder_changes": [{}]}
    ).encode()
    assert contract.validate_change_artifact("changes-latest.json", latest) == 3
    history = b'{"schema_version": 2, "file_changes": [], "folder_changes": []}\n\n' * 2
    assert contract.validate_change_artifact("changes-history.jsonl", history) == 2
    assert (
        _code(
            lambda: contract.validate_change_artifact(
                "changes-latest.json", b'{"schema_version": 1}'
            )
        )
        is ContractFailure.ARTIFACT_MALFORMED
    )


# --- enrichment --------------------------------------------------------------------


def _enrichment_row(**fields: str) -> EnrichmentRow:
    values = {
        "side": "Team",
        "drive_id": DRIVES["Team"],
        "row_no": 1,
        "item_id": "T-1",
        "source_etag": "e-1",
        "doc_type": "Submittal",
        "csi_division": "",
        "vendor": "",
        "keywords": "",
        "summary": "",
        "confidence": "high",
        "classification_method": "content_llm",
        "enrichment_status": "enriched",
        "enriched_utc": "",
        "enrichment_version": "v3",
    } | fields
    return EnrichmentRow(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("fields", "category"),
    [
        ({}, EnrichmentCategory.CURRENT_CONTENT),
        ({"confidence": "medium", "enrichment_version": "v2"}, EnrichmentCategory.CURRENT_CONTENT),
        (
            {"classification_method": "path_fallback", "confidence": ""},
            EnrichmentCategory.CURRENT_PATH_FALLBACK,
        ),
        ({"item_id": "T-404"}, EnrichmentCategory.ORPHANED_UNMATCHED),
        ({"enrichment_status": "orphaned"}, EnrichmentCategory.ORPHANED_UNMATCHED),
        (
            {"enrichment_status": "orphaned", "source_etag": ""},
            EnrichmentCategory.ORPHANED_UNMATCHED,
        ),
        ({"source_etag": ""}, EnrichmentCategory.STALE),
        ({"source_etag": "e-old"}, EnrichmentCategory.STALE),
        (
            {
                "source_etag": "e-old",
                "enrichment_status": "unresolved",
                "classification_method": "unresolved",
            },
            EnrichmentCategory.STALE,
        ),
        (
            {"enrichment_status": "unresolved", "classification_method": "unresolved"},
            EnrichmentCategory.UNRESOLVED,
        ),
        ({"enrichment_status": "unresolved"}, EnrichmentCategory.INVALID),
        ({"doc_type": "Unknown"}, EnrichmentCategory.INVALID),
        ({"doc_type": " "}, EnrichmentCategory.INVALID),
        ({"confidence": "0.9"}, EnrichmentCategory.INVALID),
        ({"classification_method": "manual"}, EnrichmentCategory.INVALID),
    ],
)
def test_the_enrichment_precedence(fields: dict[str, str], category: EnrichmentCategory) -> None:
    assert contract.classify_enrichment(_enrichment_row(**fields), {"T-1": "e-1"}) is category


def test_enrichment_counts_reconcile_to_rows_and_count_files_without_a_row(
    project: SyntheticProject,
) -> None:
    rows = [_enrichment_row(), _enrichment_row(item_id="T-404", row_no=2)]
    categories, counts = contract.enrichment_counts(rows, {"T-1": "e-1", "T-2": "e-2"})
    assert categories == (EnrichmentCategory.CURRENT_CONTENT, EnrichmentCategory.ORPHANED_UNMATCHED)
    assert counts["rows"] == sum(counts[name] for name in contract.ENRICHMENT_CATEGORIES)
    assert counts["files_without_row"] == 1
    assert counts["live_files"] == 2


def test_an_enrichment_tsv_with_a_duplicate_or_blank_id_stops(project: SyntheticProject) -> None:
    pid = project.index(two_libraries(TEAM), observed="2026-12-01T00:00:00Z")
    rows = {"Team": (Enrichment("T-1", "e-1"), Enrichment("T-2", "e-2"))}
    eid = project.enrichment(rows, dependency=pid, observed="2026-12-01T00:00:00Z")
    scope = _registry(project).libraries["Team"]
    data = project.read(
        f"{contract.publication_prefix(ENRICHMENT, eid)}/{scope.enrichment_filename}"
    )
    assert len(contract.enrichment_rows(data, scope)) == 2
    for bad in (data.replace(b"T-2\t", b"T-1\t"), data.replace(b"T-2\t", b"\t")):
        assert _code(lambda b=bad: contract.enrichment_rows(b, scope)) is (
            ContractFailure.DUPLICATE_IDENTITY
        )
    header = data.replace(b"source_etag", b"etag", 1)
    assert _code(lambda: contract.enrichment_rows(header, scope)) is ContractFailure.HEADER_INVALID


# --- catalog bounds and hostile JSON (corrective cycle) -----------------------------


@pytest.mark.parametrize(
    ("item", "code"),
    [
        (Item("T-" + "1" * 254, "Team/A.pdf", "e-1"), None),
        (Item("T-" + "1" * 255, "Team/A.pdf", "e-1"), ContractFailure.FIELD_TOO_LONG),
        (Item("T-1", "Team/A.pdf", "e" * 512), None),
        (Item("T-1", "Team/A.pdf", "e" * 513), ContractFailure.FIELD_TOO_LONG),
        (Item("T-1", "Team/A.pdf", "e-1", size=10**31), None),
        (Item("T-1", "Team/A.pdf", "e-1", size=10**32), ContractFailure.FIELD_TOO_LONG),
        (Item("T-1", "Team/" + "a" * 2043, "e-1"), None),
        (Item("T-1", "Team/" + "a" * 2049, "e-1"), ContractFailure.FIELD_TOO_LONG),
        (Item("T-1", "Team/A.pdf", "e\x00-1"), ContractFailure.INVALID_FIELD),
    ],
    ids=[
        "id_at_bound",
        "id_over",
        "etag_at_bound",
        "etag_over",
        "size_at_bound",
        "size_over",
        "name_at_bound",
        "name_over",
        "nul",
    ],
)
def test_an_index_field_beyond_the_catalog_bound_is_refused(
    project: SyntheticProject, item: Item, code: ContractFailure | None
) -> None:
    pid = project.index(two_libraries((item,)), observed="2026-12-01T00:00:00Z")
    data, entry = _index_tsv(project, pid)
    if code is None:
        assert len(_rows(project, data, entry).rows) == 1
    else:
        assert _code(lambda: _rows(project, data, entry)) is code


@pytest.mark.parametrize(
    ("row", "code"),
    [
        (Enrichment("T-1", "e-1", keywords="k" * 20000), None),
        (Enrichment("T-1", "e-1", keywords="k" * 20001), ContractFailure.FIELD_TOO_LONG),
        (Enrichment("T-1", "e-1", version="v" * 64), None),
        (Enrichment("T-1", "e-1", version="v" * 65), ContractFailure.FIELD_TOO_LONG),
        (Enrichment("T-1", "e-1", doc_type="RFI\x00"), ContractFailure.INVALID_FIELD),
    ],
    ids=["keywords_at_bound", "keywords_over", "version_at_bound", "version_over", "nul"],
)
def test_an_enrichment_field_beyond_the_catalog_bound_is_refused(
    project: SyntheticProject, row: Enrichment, code: ContractFailure | None
) -> None:
    pid = project.index(two_libraries(TEAM), observed="2026-12-01T00:00:00Z")
    eid = project.enrichment({"Team": (row,)}, dependency=pid, observed="2026-12-01T00:00:00Z")
    scope = _registry(project).libraries["Team"]
    data = project.read(
        f"{contract.publication_prefix(ENRICHMENT, eid)}/{scope.enrichment_filename}"
    )
    if code is None:
        assert len(contract.enrichment_rows(data, scope)) == 1
    else:
        assert _code(lambda: contract.enrichment_rows(data, scope)) is code


def test_hostile_json_is_invalid_not_a_crash() -> None:
    deep = b"[" * 200_000 + b"]" * 200_000
    assert _code(lambda: contract.load_json(deep)) is ContractFailure.JSON_INVALID
    assert _code(lambda: contract.load_json(b'{"a": "x\\u0000"}')) is ContractFailure.JSON_INVALID
    assert _code(lambda: contract.load_json(b'{"\\u0000": 1}')) is ContractFailure.JSON_INVALID
    assert (
        _code(lambda: contract.load_json(b'[["\\u0000"]]', failure=ContractFailure.POINTER_INVALID))
        is ContractFailure.POINTER_INVALID
    )


def test_an_envelope_last_sync_beyond_its_bound_is_invalid(project: SyntheticProject) -> None:
    pid = project.index(two_libraries(TEAM, SHARED), observed="2026-12-01T00:00:00Z")
    document = _envelope_document(project, INDEX, pid)
    document["source"]["last_sync_et"] = "x" * 200
    assert _envelope(project, INDEX, document).source_last_sync_et == "x" * 200
    document["source"]["last_sync_et"] = "x" * 201
    assert _code(lambda: _envelope(project, INDEX, document)) is ContractFailure.ENVELOPE_INVALID


def test_a_pointer_previous_of_another_kind_is_refused(project: SyntheticProject) -> None:
    _, document = _pointer_document(project)
    registry = _registry(project)
    document["previous_publication_id"] = "idx_" + "1" * 64
    assert contract.pointer(json.dumps(document).encode(), INDEX, registry).previous_publication_id
    document["previous_publication_id"] = "enr_" + "1" * 64
    assert (
        _code(lambda: contract.pointer(json.dumps(document).encode(), INDEX, registry))
        is ContractFailure.IDENTITY_MISMATCH
    )
