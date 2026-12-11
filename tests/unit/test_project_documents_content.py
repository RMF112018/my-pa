"""WP-PDI-2: the pure CONTENT contract (identity, gzip bounds, delta, metadata, fold, chain).

Every value is SYNTHETIC. The identity vectors were computed with the PDI-PUB
contract package's own `tools/build_and_validate.canonical` / `sha` /
`publication_id` (outside this repository; recorded in the WP-PDI-2 handoff).
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from my_pa.domain.project_documents import consumer_interpretation, content, contract
from my_pa.domain.project_documents.content import (
    ContentLimits,
    ObjectIdentity,
    ObjectState,
    ObjectStatus,
    ResolvedRow,
)
from my_pa.domain.project_documents.contract import ContractError, ContractFailure
from tests.pdi_publication_samples import (
    DRIVES,
    Item,
    SyntheticProject,
    deterministic_gzip,
    jsonl,
    two_libraries,
)

PROJECT = "prj_synthetic000001"


def _code(call: Callable[[], object]) -> ContractFailure:
    with pytest.raises(ContractError) as raised:
        call()
    return raised.value.code


@pytest.fixture
def project(tmp_path: Path) -> SyntheticProject:
    return SyntheticProject(tmp_path, PROJECT)


def _registry(project: SyntheticProject) -> contract.Registry:
    return contract.registry(project.registry_bytes)


# --- identity: the package's reference vectors ---------------------------------------


def test_payload_and_version_key_match_the_package_formulas() -> None:
    payload = content.payload_sha256(
        [
            {"name": "passages.jsonl.gz", "sha256": "1" * 64, "bytes": 10},
            {"name": "classification.json", "sha256": "2" * 64, "bytes": 7},
            {"name": "metadata.json", "sha256": "9" * 64, "bytes": 1},  # excluded
        ]
    )
    assert payload == "4b8a15c7c98e82627b22d5cdb97b553c42228da914e956ecb31b116d48cfaeb8"
    key = content.version_key(
        project_number="T000001",
        drive_id="b!dé",
        item_id="01ABC",
        source_etag='"{E1},3"',
        source_sha256="3" * 64,
        extraction_profile="p",
        extractor_version="x1",
        payload_sha256=payload,
    )
    assert key == "v_ea26c7e073059e1ec0dc21ce4a780709fcd4f0891b2e3d1845543ca32638d1da"
    identifier = contract.publication_id(
        "T000001",
        "content",
        "a" * 64,
        [
            {"name": "content-delta.jsonl", "sha256": "4" * 64, "bytes": 9},
            {"name": f"LIBRARIES/Team/01ABC/{key}/metadata.json", "sha256": "5" * 64, "bytes": 11},
        ],
        ["idx_" + "c" * 64, "cnt_" + "b" * 64],
    )
    assert identifier == "cnt_e400d907d572df31b2fee22a53b9630dc3b8878a977e65a752c25707004eaacb"


@pytest.mark.parametrize(
    ("item_id", "verbatim"),
    [
        ("01ABCDEF", True),
        ("a-b_c", True),
        ("i_looks-escaped", False),
        ("../etc", False),
        ("with space", False),
        ("café", False),
        ("x" * 129, False),
        ("-leading", False),
    ],
)
def test_the_item_segment_is_verbatim_only_when_safe(item_id: str, verbatim: bool) -> None:
    segment = consumer_interpretation.item_segment(item_id)
    assert (segment == item_id) is verbatim
    if not verbatim:
        assert segment.startswith("i_") and len(segment) == 66
        assert "/" not in segment and ".." not in segment


def test_object_names_parse_only_in_the_exact_shape() -> None:
    key = "v_" + "a" * 64
    assert contract.content_object_name(f"LIBRARIES/Team/T-1/{key}/metadata.json") == (
        "Team",
        "T-1",
        key,
        "metadata.json",
    )
    for bad in (
        f"LIBRARIES/Team/../{key}/metadata.json",
        f"LIBRARIES/Other/T-1/{key}/metadata.json",
        f"LIBRARIES/Team/T-1/{key}/other.json",
        f"/LIBRARIES/Team/T-1/{key}/metadata.json",
        "LIBRARIES/Team/T-1/v_short/metadata.json",
    ):
        assert contract.content_object_name(bad) is None


# --- gzip ---------------------------------------------------------------------------


def test_a_deterministic_gzip_round_trips() -> None:
    assert content.gunzip_bounded(deterministic_gzip(b"abc\n"), ContentLimits()) == b"abc\n"


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"", ContractFailure.GZIP_INVALID),
        (b"PK\x03\x04" + b"\0" * 20, ContractFailure.GZIP_INVALID),
        (gzip.compress(b"x", mtime=1), ContractFailure.GZIP_INVALID),
        (deterministic_gzip(b"abc")[:-3], ContractFailure.GZIP_INVALID),
        (deterministic_gzip(b"a") + deterministic_gzip(b"b"), ContractFailure.GZIP_INVALID),
        (deterministic_gzip(b"a") + b"\0", ContractFailure.GZIP_INVALID),
        (deterministic_gzip(b"\0" * (2 * 1024 * 1024)), ContractFailure.CONTENT_TOO_LARGE),
    ],
    ids=["empty", "zip", "mtime", "truncated", "two-members", "trailing", "bomb-ratio"],
)
def test_bad_gzip_is_refused(data: bytes, code: ContractFailure) -> None:
    assert _code(lambda: content.gunzip_bounded(data, ContentLimits())) is code


def test_the_reserved_flag_bits_are_refused() -> None:
    data = bytearray(deterministic_gzip(b"x"))
    data[3] |= 0x20
    assert _code(lambda: content.gunzip_bounded(bytes(data), ContentLimits())) is (
        ContractFailure.GZIP_INVALID
    )


def test_the_byte_ceiling_holds_below_the_ratio_floor() -> None:
    limits = ContentLimits(max_decompressed_bytes=10)
    assert _code(lambda: content.gunzip_bounded(deterministic_gzip(b"y" * 11), limits)) is (
        ContractFailure.CONTENT_TOO_LARGE
    )
    assert content.gunzip_bounded(deterministic_gzip(b"y" * 10), limits) == b"y" * 10


# --- delta rows -----------------------------------------------------------------------


def _row(**fields: object) -> dict[str, object]:
    base: dict[str, object] = {
        "operation": "invalidate",
        "library": "Team",
        "drive_id": DRIVES["Team"],
        "item_id": "T-1",
        "source_etag": "e",
        "metadata_path": None,
        "metadata_sha256": None,
        "reason": "r",
    }
    base.update(fields)
    return base


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"operation": "delete"}, ContractFailure.DELTA_INVALID),
        ({"reason": "  "}, ContractFailure.DELTA_INVALID),
        ({"metadata_path": "CONTENT/x"}, ContractFailure.DELTA_INVALID),
        ({"operation": "upsert"}, ContractFailure.DELTA_INVALID),
        ({"library": "Precon"}, ContractFailure.LIBRARY_SCOPE_MISMATCH),
        ({"drive_id": "b!other"}, ContractFailure.LIBRARY_SCOPE_MISMATCH),
        ({"source_etag": "e" * 513}, ContractFailure.FIELD_TOO_LONG),
        (
            {
                "metadata_path": f"CONTENT/LIBRARIES/Team/T-2/v_{'a' * 64}/metadata.json",
                "metadata_sha256": "a" * 64,
            },
            ContractFailure.ARTIFACT_UNSAFE,
        ),
    ],
    ids=[
        "operation",
        "blank-reason",
        "half-reference",
        "upsert-without-object",
        "unregistered-library",
        "foreign-drive",
        "long-etag",
        "other-item-folder",
    ],
)
def test_bad_delta_rows_are_refused(
    project: SyntheticProject, fields: dict[str, object], code: ContractFailure
) -> None:
    data = jsonl([_row(**fields)])
    assert _code(lambda: content.delta_rows(data, _registry(project), ContentLimits())) is code


def test_an_upsert_and_an_invalidation_of_one_object_may_share_a_delta(
    project: SyntheticProject,
) -> None:
    """The schema permits it (rows apply in order); the same row twice stays refused."""
    reg = _registry(project)
    path = f"CONTENT/LIBRARIES/Team/T-1/v_{'a' * 64}/metadata.json"
    upsert = _row(operation="upsert", metadata_path=path, metadata_sha256="b" * 64, reason=None)
    invalidate = _row(metadata_path=path, metadata_sha256="b" * 64)
    rows = content.delta_rows(jsonl([upsert, invalidate]), reg, ContentLimits())
    assert [r.operation for r in rows] == ["upsert", "invalidate"]
    assert (
        _code(lambda: content.delta_rows(jsonl([upsert, upsert]), reg, ContentLimits()))
        is ContractFailure.DUPLICATE_IDENTITY
    )


@pytest.mark.parametrize(
    ("reason", "withheld"),
    [
        ("access_revoked", "access_revoked"),
        ("Access-Revoked: sharing removed", "access_revoked"),
        ("out_of_scope", "out_of_scope"),
        ("removed", "removed"),
        ("deleted", "removed"),
        ("deleted_confirmed: gone", "removed"),
        ("re-extracted", None),
        ("superseded removed", None),
        ("  ", None),
        (None, None),
    ],
)
def test_an_invalidation_reason_maps_to_a_withholding(
    reason: str | None, withheld: str | None
) -> None:
    assert content.withholding(reason) == withheld


def test_delta_rows_are_bounded_and_unique(project: SyntheticProject) -> None:
    reg = _registry(project)
    assert (
        _code(lambda: content.delta_rows(jsonl([_row(), _row()]), reg, ContentLimits()))
        is ContractFailure.DUPLICATE_IDENTITY
    )
    assert (
        _code(
            lambda: content.delta_rows(
                jsonl([_row(source_etag="a"), _row(source_etag="b")]),
                reg,
                ContentLimits(max_delta_rows=1),
            )
        )
        is ContractFailure.CONTENT_TOO_LARGE
    )
    assert _code(lambda: content.delta_rows(b"{}\n\n", reg, ContentLimits())) is (
        ContractFailure.DELTA_INVALID
    )


# --- objects --------------------------------------------------------------------------


def _object(project: SyntheticProject, **kwargs: object) -> tuple[content.ContentMetadata, bytes]:
    project.index(
        two_libraries([Item("T-1", "Team/a.pdf", "etag-1")]), observed="2026-12-01T00:00:00Z"
    )
    found = project.content_object("Team", "T-1", "etag-1", **kwargs)  # type: ignore[arg-type]
    folder = project.root / "CONTENT" / found.directory
    meta = content.metadata(
        (folder / "metadata.json").read_bytes(), _registry(project), directory=found.directory
    )
    return meta, (folder / "passages.jsonl.gz").read_bytes()


def test_a_synthetic_object_validates_end_to_end(project: SyntheticProject) -> None:
    meta, stream = _object(project, passages=(("page:1", "a"), ("page:2", "b")))
    found = content.passages(stream, meta, ContentLimits())
    assert [(p.ordinal, p.locator, p.text) for p in found] == [
        (1, "page:1", "a"),
        (2, "page:2", "b"),
    ]
    assert meta.identity == ObjectIdentity(DRIVES["Team"], "T-1", "etag-1")


def test_metadata_in_the_wrong_folder_is_refused(project: SyntheticProject) -> None:
    project.index(
        two_libraries([Item("T-1", "Team/a.pdf", "etag-1")]), observed="2026-12-01T00:00:00Z"
    )
    found = project.content_object("Team", "T-1", "etag-1")
    data = (project.root / "CONTENT" / found.directory / "metadata.json").read_bytes()
    other = found.directory.replace("/T-1/", "/T-2/")
    assert (
        _code(lambda: content.metadata(data, _registry(project), directory=other))
        is ContractFailure.OBJECT_MISMATCH
    )


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"payload_sha256": "0" * 64}, ContractFailure.PAYLOAD_MISMATCH),
        ({"version_key": "v_" + "0" * 64}, ContractFailure.VERSION_KEY_MISMATCH),
        ({"my_pa_project_id": "prj_other0000000001"}, ContractFailure.IDENTITY_MISMATCH),
        ({"source_sha256": "XYZ"}, ContractFailure.METADATA_INVALID),
        ({"gaps": ["g"] * 1001}, ContractFailure.FIELD_TOO_LONG),
        ({"extra": 1}, ContractFailure.METADATA_INVALID),
        ({"inspected_units": 2**31}, ContractFailure.INTEGER_OUT_OF_RANGE),
        ({"total_units": 2**31}, ContractFailure.INTEGER_OUT_OF_RANGE),
    ],
    ids=[
        "payload",
        "version-key",
        "project",
        "sha-shape",
        "gap-count",
        "extra-key",
        "inspected-over-int32",
        "total-over-int32",
    ],
)
def test_bad_metadata_is_refused(
    project: SyntheticProject, override: dict[str, object], code: ContractFailure
) -> None:
    with pytest.raises(ContractError) as raised:
        _object(project, metadata_override=override)
    assert raised.value.code is code


def test_passages_must_belong_to_their_object(project: SyntheticProject) -> None:
    meta, _ = _object(project)
    foreign = {
        "drive_id": DRIVES["Team"],
        "item_id": "T-2",
        "source_etag": "etag-1",
        "source_sha256": meta.source_sha256,
        "locator": "p",
        "text": "t",
        "extractor_version": meta.extractor_version,
        "extraction_method": "m",
        "coverage": "partial",
    }
    stream = deterministic_gzip(jsonl([foreign]))
    assert _code(lambda: content.passages(stream, meta, ContentLimits())) is (
        ContractFailure.OBJECT_MISMATCH
    )
    nul = {**foreign, "item_id": "T-1", "text": ""}
    assert (
        _code(lambda: content.passages(deterministic_gzip(jsonl([nul])), meta, ContentLimits()))
        is ContractFailure.PASSAGE_INVALID
    )


@pytest.mark.parametrize(
    ("locator", "text", "code"),
    [
        ("p" * 301, "t", ContractFailure.FIELD_TOO_LONG),
        ("p", "t" * 20_001, ContractFailure.FIELD_TOO_LONG),
        ("", "t", ContractFailure.PASSAGE_INVALID),
        ("p", "a\u0000b", ContractFailure.PASSAGE_INVALID),
    ],
    ids=["locator-301", "text-20001", "empty-locator", "nul"],
)
def test_passage_bounds_are_enforced(
    project: SyntheticProject, locator: str, text: str, code: ContractFailure
) -> None:
    meta, _ = _object(project)
    record = {
        "drive_id": DRIVES["Team"],
        "item_id": "T-1",
        "source_etag": "etag-1",
        "source_sha256": meta.source_sha256,
        "locator": locator,
        "text": text,
        "extractor_version": meta.extractor_version,
        "extraction_method": "m",
        "coverage": "partial",
    }
    stream = deterministic_gzip(jsonl([record]))
    assert _code(lambda: content.passages(stream, meta, ContentLimits())) is code


def test_a_passages_size_over_the_catalog_bound_is_out_of_range(
    project: SyntheticProject,
) -> None:
    """`passages_bytes` is BIGINT with a 1 GiB CHECK: refused before any insert."""
    project.index(
        two_libraries([Item("T-1", "Team/a.pdf", "etag-1")]), observed="2026-12-01T00:00:00Z"
    )
    found = project.content_object("Team", "T-1", "etag-1")
    document = json.loads(
        (project.root / "CONTENT" / found.directory / "metadata.json").read_bytes()
    )
    for artifact in document["artifacts"]:
        if artifact["name"] == content.PASSAGES:
            artifact["bytes"] = content.MAX_PASSAGES_BYTES + 1
    data = json.dumps(document).encode()
    assert (
        _code(lambda: content.metadata(data, _registry(project), directory=found.directory))
        is ContractFailure.INTEGER_OUT_OF_RANGE
    )


def test_row_counts_are_clamped_to_the_catalog_bound(
    project: SyntheticProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delta rows and passages per object never exceed the tables' CHECK bound."""
    monkeypatch.setattr(content, "MAX_ROWS_PER_TABLE", 1)
    reg = _registry(project)
    rows = jsonl([_row(source_etag="a"), _row(source_etag="b")])
    assert _code(lambda: content.delta_rows(rows, reg, ContentLimits())) is (
        ContractFailure.CONTENT_TOO_LARGE
    )
    meta, stream = _object(project, passages=(("page:1", "a"), ("page:2", "b")))
    assert _code(lambda: content.passages(stream, meta, ContentLimits())) is (
        ContractFailure.CONTENT_TOO_LARGE
    )


def test_the_passage_row_limit_is_enforced(project: SyntheticProject) -> None:
    meta, stream = _object(project, passages=(("a", "1"), ("b", "2")))
    assert (
        _code(lambda: content.passages(stream, meta, ContentLimits(max_passage_rows=1)))
        is ContractFailure.CONTENT_TOO_LARGE
    )


@pytest.mark.parametrize(
    ("evidence", "confidence"),
    [(False, "high"), (True, None)],
    ids=["no-evidence", "no-confidence"],
)
def test_an_unsupported_content_llm_role_is_kept_unknown(
    project: SyntheticProject, evidence: bool, confidence: str | None
) -> None:
    """PLAT-08 "leave it unknown": schema-valid, so stored, never refused."""
    meta, stream = _object(project)
    found = content.passages(stream, meta, ContentLimits())
    cited = [{"locator": found[0].locator, "quote": found[0].text}] if evidence else []
    document = {
        "contract": "pdi-classification-v1",
        "drive_id": meta.drive_id,
        "item_id": meta.item_id,
        "source_etag": meta.source_etag,
        "source_sha256": meta.source_sha256,
        "primary_role": "Submittal",
        "secondary_roles": [],
        "primary_evidence": cited,
        "classification_method": "content_llm",
        "confidence": confidence,
        "summary": "s",
        "observations": [],
        "model_version": None,
        "prompt_version": None,
    }
    labelled = content.classification(json.dumps(document).encode(), meta, found)
    (role,) = [row for row in labelled.rows if row.kind == "primary_role"]
    assert (role.value, role.status, role.label) == ("Submittal", "unknown", "unknown")


def test_a_supported_content_llm_role_is_advisory(project: SyntheticProject) -> None:
    meta, stream = _object(project)
    found = content.passages(stream, meta, ContentLimits())
    document = {
        "contract": "pdi-classification-v1",
        "drive_id": meta.drive_id,
        "item_id": meta.item_id,
        "source_etag": meta.source_etag,
        "source_sha256": meta.source_sha256,
        "primary_role": "Submittal",
        "secondary_roles": [],
        "primary_evidence": [{"locator": found[0].locator, "quote": found[0].text}],
        "classification_method": "content_llm",
        "confidence": "high",
        "summary": "s",
        "observations": [],
        "model_version": None,
        "prompt_version": None,
    }
    labelled = content.classification(json.dumps(document).encode(), meta, found)
    (role,) = [row for row in labelled.rows if row.kind == "primary_role"]
    assert (role.status, role.label) == ("advisory", "advisory")


# --- split -------------------------------------------------------------------------------


@pytest.mark.parametrize("size", [1, 5, 17, 100])
def test_split_passage_covers_the_text_exactly_once(size: int) -> None:
    text = "alpha beta gamma delta epsilon zeta eta theta " * 3
    spans = content.split_passage(text, size)
    assert "".join(text[a:b] for a, b in spans) == text
    assert all(0 < b - a <= size for a, b in spans)
    assert all(spans[i][1] == spans[i + 1][0] for i in range(len(spans) - 1))


# --- fold ----------------------------------------------------------------------------------


def _resolved(row_no: int, op: str, key: str | None, etag: str = "e1") -> ResolvedRow:
    return ResolvedRow(
        row_no, op, ObjectIdentity("d", "i", etag), key, None if op == "upsert" else "r"
    )


def test_the_fold_follows_the_latest_row_and_leaves_unnamed_objects() -> None:
    identities = {
        "v_a": ObjectIdentity("d", "i", "e1"),
        "v_b": ObjectIdentity("d", "i", "e1"),
        "v_c": ObjectIdentity("d", "j", "e2"),
    }
    state: dict[str, ObjectState] = {}
    content.apply_delta(
        state,
        identities,
        [
            _resolved(1, "upsert", "v_a"),
            _resolved(2, "upsert", "v_b"),
            _resolved(3, "upsert", "v_c"),
        ],
        "adm_1",
    )
    touched = content.apply_delta(state, identities, [_resolved(1, "invalidate", None)], "adm_2")
    assert touched == {"v_a", "v_b"}
    assert state["v_c"] == ObjectState(ObjectStatus.VALID, "adm_1", 3, None)
    assert state["v_a"].status is ObjectStatus.INVALIDATED
    content.apply_delta(state, identities, [_resolved(1, "upsert", "v_a")], "adm_3")
    assert state["v_a"] == ObjectState(ObjectStatus.VALID, "adm_3", 1, None)
    assert content.state_digest(state) != content.state_digest({**state, "v_b": state["v_a"]})


# --- chain ---------------------------------------------------------------------------------


def _walk(
    links: dict[str, str | None], target: str, head: str | None, admitted: set[str], depth: int = 64
) -> tuple[str, ...]:
    return content.resolve_chain(
        target, links.__getitem__, head=head, admitted=admitted.__contains__, max_depth=depth
    )


def test_a_fork_is_named_at_the_first_admitted_generation_without_walking_history() -> None:
    """The walk stops at an admitted non-head generation: it never re-reads applied history."""
    links: dict[str, str | None] = {"a1": None, "a2": "a1", "a3": "a2", "h": "a3", "t": "a3"}
    asked: list[str] = []

    def predecessor(publication: str) -> str | None:
        asked.append(publication)
        return links[publication]

    with pytest.raises(ContractError) as raised:
        content.resolve_chain(
            "t", predecessor, head="h", admitted={"a1", "a2", "a3", "h"}.__contains__, max_depth=2
        )
    assert raised.value.code is ContractFailure.CHAIN_FORK
    assert asked == ["t"]


def test_the_chain_resolves_oldest_first_to_the_head() -> None:
    links = {"c3": "c2", "c2": "c1", "c1": None}
    assert _walk(links, "c3", "c1", {"c1"}) == ("c2", "c3")
    assert _walk(links, "c3", None, set()) == ("c1", "c2", "c3")


@pytest.mark.parametrize(
    ("links", "head", "admitted", "depth", "code"),
    [
        (
            {"c3": "c2", "c2": "c1", "c1": None},
            "c2b",
            {"c1", "c2b"},
            64,
            ContractFailure.CHAIN_FORK,
        ),
        ({"c3": None}, "c1", {"c1"}, 64, ContractFailure.CHAIN_FORK),
        ({"c3": "c2", "c2": "c3"}, None, set(), 64, ContractFailure.CHAIN_CYCLE),
        ({"c3": "c2", "c2": "c1", "c1": None}, None, set(), 2, ContractFailure.CHAIN_TOO_DEEP),
    ],
    ids=["admitted-non-head", "root-with-head", "cycle", "too-deep"],
)
def test_bad_chains_are_refused(
    links: dict[str, str | None],
    head: str | None,
    admitted: set[str],
    depth: int,
    code: ContractFailure,
) -> None:
    assert _code(lambda: _walk(links, "c3", head, admitted, depth)) is code
