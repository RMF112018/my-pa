"""WP-PDI-12: the pure CONTENT builder, its classification mapping, delta and replay.

Synthetic only. Every built object and generation is checked by the consumer's
own WP-PDI-2 validators (the builder calls them before returning); these tests
pin the producer's choices: exact identities, determinism, honest coverage,
the unbound refusal, the wire classification mapping and compaction/replay.
"""

from __future__ import annotations

import gzip
import json
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from my_pa.domain.project_documents import content, contract
from my_pa.domain.project_documents import content_writer as w
from my_pa.domain.project_documents.consumer_interpretation import (
    content_object_dir,
    payload_sha256,
    version_key,
)
from my_pa.domain.project_documents.contract import ContractError, ContractFailure
from tests.pdi_publication_samples import DRIVES, SyntheticProject

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
SHA = "a" * 64
ETAG = '"{SYNTH-0001},3"'


@pytest.fixture
def project(tmp_path: Path) -> SyntheticProject:
    return SyntheticProject(tmp_path, "prj_writerunit0001")


@pytest.fixture
def registry(project: SyntheticProject) -> contract.Registry:
    return contract.registry(project.registry_bytes)


def source(**overrides: object) -> w.SourceVersion:
    values: dict[str, object] = {
        "library": "Team",
        "drive_id": DRIVES["Team"],
        "item_id": "01SYNTHETICITEM0001",
        "source_etag": ETAG,
        "source_sha256": SHA,
        "binding_status": "verified",
        "binding_etag": ETAG,
        "binding_sha256": SHA,
        "verified_utc": T0,
        "web_url": "https://example.invalid/synthetic/report.pdf",
    }
    values.update(overrides)
    return w.SourceVersion(**values)  # type: ignore[arg-type]


def staged(
    *, truncated: bool = False, coverage: str = "complete_for_profile"
) -> w.StagedExtraction:
    return w.StagedExtraction(
        extractor_id="pdf",
        profile="pdi-pdf-v1",
        engine_version="synthetic-engine 1.0",
        coverage=coverage,
        inspected_units=2,
        total_units=2,
        gaps=(),
        truncated=truncated,
        passages=(
            w.StagedText(
                "page 1",
                "Synthetic RFI 12 about the level 2 slab.",
                "pdf_text_layer",
                "complete_for_profile",
                False,
            ),
            w.StagedText(
                "page 2",
                "Response requested by the synthetic engineer.",
                "pdf_text_layer",
                "complete_for_profile",
                truncated,
            ),
        ),
    )


def model_doc_type(**overrides: object) -> w.ClassificationValue:
    values: dict[str, object] = {
        "field": "doc_type",
        "value": "RFI",
        "method": "local_model",
        "confidence": 0.85,
        "label": "advisory",
        "refs": (("page 1", None, 10, 16),),
        "model": "synthetic-model",
        "prompt_version": "synthetic-prompt-v1",
    }
    values.update(overrides)
    return w.ClassificationValue(**values)  # type: ignore[arg-type]


# --- one object ------------------------------------------------------------------------


def test_the_object_uses_the_consumer_identity_formulas(registry: contract.Registry) -> None:
    built = w.build_object(registry, source(), staged())
    artifacts = [
        {"name": name, "sha256": contract.sha256_hex(data), "bytes": len(data)}
        for name, data in built.files.items()
        if name != content.METADATA
    ]
    digest = payload_sha256(artifacts)
    assert built.version_key == version_key(
        project_number=registry.project_number,
        drive_id=DRIVES["Team"],
        item_id="01SYNTHETICITEM0001",
        source_etag=ETAG,
        source_sha256=SHA,
        extraction_profile="pdi-pdf-v1",
        extractor_version="synthetic-engine 1.0",
        payload_sha256=digest,
    )
    assert built.directory == content_object_dir("Team", "01SYNTHETICITEM0001", built.version_key)
    meta = json.loads(built.files[content.METADATA])
    assert meta["payload_sha256"] == digest
    assert meta["extraction_profile"] == "pdi-pdf-v1"
    assert meta["source_verified_utc"] == "2026-12-01T08:00:00Z"
    rows = gzip.decompress(built.files[content.PASSAGES]).decode().splitlines()
    assert [json.loads(row)["locator"] for row in rows] == ["page 1", "page 2"]


def test_the_same_input_gives_the_same_bytes(registry: contract.Registry) -> None:
    first = w.build_object(registry, source(), staged(), [model_doc_type()])
    second = w.build_object(registry, source(), staged(), [model_doc_type()])
    assert dict(first.files) == dict(second.files)
    stream = first.files[content.PASSAGES]
    assert stream[4:8] == b"\x00\x00\x00\x00"  # gzip mtime 0
    assert stream == w.deterministic_gzip(gzip.decompress(stream))


def test_a_rebuild_reuses_the_recorded_verification_and_link(registry: contract.Registry) -> None:
    first = w.build_object(registry, source(), staged())
    later = source(verified_utc=T0 + timedelta(days=3), web_url=None)
    plain = w.build_object(registry, later, staged())
    assert plain.version_key == first.version_key  # identity ignores both
    assert plain.files[content.METADATA] != first.files[content.METADATA]
    reused = w.build_object(
        registry,
        later,
        staged(),
        recorded_verified_utc=first.verified_utc,
        recorded_web_url=first.web_url,
        reuse_recorded=True,
    )
    assert dict(reused.files) == dict(first.files)


@pytest.mark.parametrize(
    "overrides",
    [
        {"binding_status": "candidate"},
        {"binding_status": "conflict"},
        {"binding_status": "revoked"},
        {"binding_etag": '"{SYNTH-0001},2"'},
        {"binding_sha256": "b" * 64},
        {"binding_sha256": None},
    ],
    ids=["candidate", "conflict", "revoked", "other_etag", "other_bytes", "no_bytes"],
)
def test_an_unbound_version_is_never_emitted(
    registry: contract.Registry, overrides: dict[str, object]
) -> None:
    with pytest.raises(w.UnboundSourceError):
        w.build_object(registry, source(**overrides), staged())


def test_truncated_text_is_partial_with_a_gap(registry: contract.Registry) -> None:
    built = w.build_object(registry, source(), staged(truncated=True))
    meta = json.loads(built.files[content.METADATA])
    assert meta["coverage"] == "partial"
    assert any(gap.startswith("truncated") for gap in meta["gaps"])
    unavailable = w.build_object(registry, source(), staged(coverage="bogus"))
    assert json.loads(unavailable.files[content.METADATA])["coverage"] == "unavailable"


def test_an_object_without_text_is_refused(registry: contract.Registry) -> None:
    empty = w.StagedExtraction("pdf", "pdi-pdf-v1", None, "metadata_only", 0, 1, (), False, ())
    with pytest.raises(ContractError):
        w.build_object(registry, source(), empty)


def test_a_held_pages_placeholder_is_never_built_into_the_object(
    registry: contract.Registry,
) -> None:
    """WP-PDI-20d corrective 4: `build_object` itself drops placeholders (`page_pending`)."""
    base = staged()
    marker = w.StagedText("page 3", "[page 3: not yet extracted]", "page_pending", "partial", False)
    built = w.build_object(registry, source(), replace(base, passages=(*base.passages, marker)))
    rows = gzip.decompress(built.files[content.PASSAGES]).decode().splitlines()
    assert [json.loads(row)["locator"] for row in rows] == ["page 1", "page 2"]
    assert all("not yet extracted" not in row for row in rows)
    meta = json.loads(built.files[content.METADATA])
    assert meta["coverage"] == "partial"
    assert "pages 3: pending" in meta["gaps"]
    alone = replace(base, passages=(marker,))
    with pytest.raises(ContractError):
        w.build_object(registry, source(), alone)


def test_a_library_outside_the_registry_is_refused(registry: contract.Registry) -> None:
    with pytest.raises(ContractError) as raised:
        w.build_object(registry, source(library="Precon"), staged())
    assert raised.value.code is ContractFailure.LIBRARY_SCOPE_MISMATCH


# --- classification ----------------------------------------------------------------------


def _classification(built: w.BuiltObject) -> dict[str, object] | None:
    data = built.files.get(content.CLASSIFICATION)
    return None if data is None else json.loads(data)


def test_a_model_doc_type_with_passage_evidence_is_content_llm(
    registry: contract.Registry,
) -> None:
    role = w.ClassificationValue(
        "role",
        "submittal_response",
        "lexical_rule",
        0.7,
        "advisory",
        refs=(("page 2", None, None, None),),
    )
    ident = w.ClassificationValue(
        "identifier",
        "RFI 12",
        "lexical_rule",
        0.9,
        "captured",
        qualifier="rfi",
        refs=(("page 1", "RFI 12", None, None),),
    )
    built = w.build_object(registry, source(), staged(), [model_doc_type(), role, ident])
    doc = _classification(built)
    assert doc is not None
    assert doc["classification_method"] == "content_llm"
    assert doc["confidence"] == "high"
    assert doc["primary_evidence"] == [{"locator": "page 1", "quote": "RFI 12"}]
    assert doc["model_version"] == "synthetic-model"
    assert doc["secondary_roles"][0]["role"] == "submittal_response"  # type: ignore[index]
    assert doc["observations"] == [
        {
            "field": "identifier.rfi",
            "value": "RFI 12",
            "status": "observed",
            "evidence": [{"locator": "page 1", "quote": "RFI 12"}],
        }
    ]
    meta = json.loads(built.files[content.METADATA])
    assert meta["model_version"] == "synthetic-model"


def test_a_path_doc_type_is_path_fallback_without_the_path(registry: contract.Registry) -> None:
    path = w.ClassificationValue("doc_type", "Drawing", "path_metadata", 0.6, "advisory")
    built = w.build_object(registry, source(), staged(), [path])
    doc = _classification(built)
    assert doc is not None
    assert (doc["classification_method"], doc["confidence"], doc["primary_evidence"]) == (
        "path_fallback",
        None,
        [],
    )
    assert b"Synthetic/" not in built.files[content.CLASSIFICATION]


def test_lexical_only_classification_stays_native(registry: contract.Registry) -> None:
    lexical = w.ClassificationValue(
        "doc_type", "RFI", "lexical_rule", 0.9, "advisory", refs=(("page 1", None, None, None),)
    )
    built = w.build_object(registry, source(), staged(), [lexical])
    assert content.CLASSIFICATION not in built.files


def test_evidence_outside_the_object_is_never_cited(registry: contract.Registry) -> None:
    elsewhere = model_doc_type(refs=(("page 9", None, None, None),))
    path = w.ClassificationValue("doc_type", "Report", "path_metadata", 0.5, "advisory")
    built = w.build_object(registry, source(), staged(), [elsewhere, path])
    doc = _classification(built)
    assert doc is not None and doc["classification_method"] == "path_fallback"


# --- delta: compaction and replay -----------------------------------------------------


def _native(key: str, item: str = "i1", etag: str = "e1") -> w.NativeObject:
    return w.NativeObject(
        key,
        "Team",
        DRIVES["Team"],
        item,
        etag,
        SHA,
        "pdi-pdf-v1",
        f"CONTENT/LIBRARIES/Team/{item}/{key}/metadata.json",
        "c" * 64,
    )


def _upsert(obj: w.NativeObject) -> w.DeltaOp:
    return w.DeltaOp(
        "upsert",
        obj.library,
        obj.drive_id,
        obj.item_id,
        obj.source_etag,
        obj.version_key,
        obj.metadata_path,
        obj.metadata_sha256,
        None,
    )


def test_compaction_keeps_the_last_row_per_object_and_never_changes_the_fold() -> None:
    known = {f"v_{n:064x}": _native(f"v_{n:064x}", item=f"i{n}") for n in range(6)}
    rng = random.Random(12)  # noqa: S311 - a reproducible test seed
    for _ in range(300):
        ops = []
        for _ in range(rng.randint(1, 12)):
            obj = known[rng.choice(sorted(known))]
            ops.append(
                _upsert(obj) if rng.random() < 0.6 else obj.invalidate("superseded_by_rebuild")
            )
        start = {k: v for k, v in known.items() if rng.random() < 0.5}
        compacted = w.compact(ops)
        assert w.fold(start, compacted, known) == w.fold(start, ops, known)
        assert len({op.version_key for op in compacted}) == len(compacted)
        # Replay is idempotent: folding the same rows twice is folding them once.
        once = w.fold(start, ops, known)
        assert w.fold(once, ops, known) == once


def test_replay_refuses_an_upsert_of_an_unknown_object() -> None:
    with pytest.raises(ValueError, match="does not know"):
        w.fold({}, [_upsert(_native("v_" + "1" * 64))], {})


def test_delta_ops_round_trip_their_json() -> None:
    op = _native("v_" + "2" * 64).invalidate("binding_conflict")
    assert w.DeltaOp.from_json(json.loads(json.dumps(op.to_json()))) == op


# --- the generation and its pointer -----------------------------------------------------


def _index() -> w.IndexDependency:
    return w.IndexDependency(
        publication_id="idx_" + "d" * 64,
        libraries={
            "Team": {
                "sync_state": "verified_success",
                "last_success_utc": "2026-12-01T00:00:00Z",
                "item_index_sha256": "e" * 64,
            }
        },
        source_state="verified_sharepoint_publication",
        source_manifest_sha256="f" * 64,
        source_last_sync_et="2026-12-01 00:00:00",
        source_observed_utc=T0,
    )


def test_a_generation_is_valid_deterministic_and_names_its_dependencies(
    project: SyntheticProject, registry: contract.Registry
) -> None:
    built = w.build_object(registry, source(), staged())
    first = w.build_generation(
        registry,
        project.registry_bytes,
        _index(),
        None,
        [built.upsert()],
        [built],
        created=T0,
        run_reference=None,
    )
    again = w.build_generation(
        registry,
        project.registry_bytes,
        _index(),
        None,
        [built.upsert()],
        [built],
        created=T0,
        run_reference=None,
    )
    assert (first.publication_id, first.envelope, first.delta) == (
        again.publication_id,
        again.envelope,
        again.delta,
    )
    envelope = json.loads(first.envelope)
    assert envelope["dependencies"] == ["idx_" + "d" * 64]
    assert envelope["producer"]["name"] == w.PRODUCER_NAME
    assert envelope["source"]["observation_basis"] == w.OBSERVATION_BASIS
    names = {a["name"] for a in envelope["artifacts"]}
    assert {f"{built.directory}/{f}" for f in built.files} <= names
    second = w.build_generation(
        registry,
        project.registry_bytes,
        _index(),
        first.publication_id,
        [_native(built.version_key).invalidate("binding_conflict")],
        [],
        created=T0,
        run_reference=None,
    )
    assert sorted(json.loads(second.envelope)["dependencies"]) == sorted(
        ["idx_" + "d" * 64, first.publication_id]
    )
    pointer = w.pointer_bytes(
        registry,
        second.publication_id,
        second.envelope,
        committed=T0,
        source_observed=T0,
        previous=first.publication_id,
    )
    parsed = contract.pointer(pointer, contract.PublicationKind.CONTENT, registry)
    assert parsed.previous_publication_id == first.publication_id


def test_an_introduced_object_must_be_upserted(
    project: SyntheticProject, registry: contract.Registry
) -> None:
    built = w.build_object(registry, source(), staged())
    other = _native("v_" + "3" * 64)
    with pytest.raises(ContractError) as raised:
        w.build_generation(
            registry,
            project.registry_bytes,
            _index(),
            None,
            [other.invalidate("superseded_by_rebuild")],
            [built],
            created=T0,
            run_reference=None,
        )
    assert raised.value.code is ContractFailure.ARTIFACT_UNREFERENCED


def test_an_empty_generation_is_refused(
    project: SyntheticProject, registry: contract.Registry
) -> None:
    with pytest.raises(ValueError, match="at least one row"):
        w.build_generation(
            registry,
            project.registry_bytes,
            _index(),
            None,
            [],
            [],
            created=T0,
            run_reference=None,
        )


def test_metadata_and_classification_name_the_same_model(registry: contract.Registry) -> None:
    # A model value without a prompt version never names the provenance of either document.
    summary = model_doc_type(
        field="summary", value="Synthetic summary.", model="a-model", prompt_version=None
    )
    built = w.build_object(registry, source(), staged(), [model_doc_type(), summary])
    doc = _classification(built)
    meta = json.loads(built.files[content.METADATA])
    assert doc is not None
    assert (meta["model_version"], meta["prompt_version"]) == (
        doc["model_version"],
        doc["prompt_version"],
    )
    assert meta["model_version"] == "synthetic-model"
    assert meta["prompt_version"] == "synthetic-prompt-v1"


# --- binding violations ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("fact", "expected"),
    [
        (None, None),
        (w.BindingFact("verified", "e1", SHA, "e1"), None),
        (w.BindingFact("conflict", "e1", SHA, "e2"), None),  # history: not current
        (w.BindingFact("conflict", "e1", SHA, "e1"), "binding_conflict"),
        (w.BindingFact("revoked", "e1", SHA, "e1"), "binding_revoked"),
        (w.BindingFact("verified", "e1", "b" * 64, "e1"), "binding_bytes_changed"),
        (w.BindingFact(None, None, None, "e1"), "binding_missing"),
        (w.BindingFact("verified", "e0", SHA, "e1"), "binding_missing"),
    ],
)
def test_binding_violations(fact: w.BindingFact | None, expected: str | None) -> None:
    assert w.binding_violation(_native("v_" + "4" * 64), fact) == expected
    if expected is not None:
        assert content.withholding(expected) is None  # never sticky


@pytest.mark.parametrize(
    ("fact", "expected"),
    [
        (w.BindingFact("verified", "e1", SHA, "e1"), None),
        (w.BindingFact("verified", "e1", SHA, "e2"), None),  # verified, no longer current
        (None, "binding_missing"),
        (w.BindingFact(None, None, None, "e1"), "binding_missing"),
        (w.BindingFact("verified", "e2", SHA, "e2"), "binding_version_changed"),
        (w.BindingFact("conflict", "e1", SHA, "e2"), "binding_conflict"),  # history too
        (w.BindingFact("verified", "e1", "b" * 64, "e1"), "binding_bytes_changed"),
    ],
)
def test_a_promoted_object_needs_a_verified_binding_current_or_not(
    fact: w.BindingFact | None, expected: str | None
) -> None:
    assert w.strict_binding_violation(_native("v_" + "4" * 64), fact) == expected


# --- the queue's order ----------------------------------------------------------------


def test_new_items_come_first_alternating_libraries() -> None:
    from my_pa.application.project_document_content_writer import _round_robin

    def candidate(drive: str, item: str) -> w.Candidate:
        return w.Candidate(
            "Team",
            drive,
            item,
            "e",
            None,
            SHA,
            "verified",
            "e",
            SHA,
            T0,
            "pdf",
            "pdi-pdf-v1",
            None,
            "complete_for_profile",
            1,
            1,
            (),
            False,
            1,
            "none",
        )

    queue = {
        "d1": [candidate("d1", "a"), candidate("d1", "b"), candidate("d1", "c")],
        "d2": [candidate("d2", "x"), candidate("d2", "y")],
    }
    order = [(c.drive_id, c.item_id) for c in _round_robin(queue, {("d1", "a")})]
    assert order == [("d1", "b"), ("d2", "x"), ("d1", "c"), ("d2", "y"), ("d1", "a")]


# --- WP-PDI-19: completeness and adopted metadata ---------------------------------------


def _done(
    coverage: str = "partial", units: int | None = 2, passages: int = 2, *locators: str
) -> w.Completeness:
    return w.Completeness(
        coverage=coverage,
        inspected_units=units,
        passages=passages,
        locators=frozenset(locators or ("page 1", "page 2")),
    )


@pytest.mark.parametrize(
    ("new", "old", "expected"),
    [
        # 1. a better coverage rank alone supersedes (even with other locators)
        (_done("complete_for_profile", 1, 1, "p1"), _done(), True),
        # 2. a worse coverage rank never does
        (
            _done("partial", 9, 9, *(f"page {i}" for i in range(1, 10))),
            _done("complete_for_profile"),
            False,
        ),
        # 3. equal rank: more passages, nothing lost
        (_done("partial", 2, 3, "page 1", "page 2", "page 3"), _done(), True),
        # 3. equal rank: more inspected units, nothing lost
        (_done("partial", 3, 2), _done(), True),
        # the production flap: 3 passages back to 2, one page fewer inspected
        (_done("partial", 2, 2), _done("partial", 3, 3, "page 1", "page 2", "page 3"), False),
        # coverage going backwards: 13 pages inspected -> 12
        (_done("partial", 12, 2), _done("partial", 13, 2), False),
        # only gaps or other metadata changed: not more complete
        (_done(), _done(), False),
        # more passages but a locator lost
        (_done("partial", 2, 3, "page 1", "page 3", "page 4"), _done(), False),
        # more passages but fewer pages inspected
        (_done("partial", 1, 3, "page 1", "page 2", "page 3"), _done(), False),
        # a missing count is 0
        (_done("partial", None, 2), _done("partial", 1, 2), False),
        (_done("partial", 1, 2), _done("partial", None, 2), True),
    ],
)
def test_more_complete_is_strict_and_deterministic(
    new: w.Completeness, old: w.Completeness, expected: bool
) -> None:
    assert w.more_complete(new, old) is expected
    # Antisymmetric: two builds never each supersede the other (no flapping).
    assert not (w.more_complete(new, old) and w.more_complete(old, new))


def test_a_built_object_carries_its_completeness(registry: contract.Registry) -> None:
    built = w.build_object(registry, source(), staged(coverage="partial"))
    assert built.completeness == w.Completeness(
        coverage="partial", inspected_units=2, passages=2, locators=frozenset({"page 1", "page 2"})
    )


def test_a_rebuild_adopts_the_written_metadata_of_its_version_key(
    registry: contract.Registry,
) -> None:
    first = w.build_object(registry, source(), staged(coverage="partial"))
    regapped = w.StagedExtraction(
        **{
            **{f: getattr(staged(coverage="partial"), f) for f in w.StagedExtraction.__slots__},
            "gaps": ("pages 3-5",),
            "inspected_units": 1,
        }
    )
    rebuilt = w.build_object(registry, source(verified_utc=T0 + timedelta(days=1)), regapped)
    assert rebuilt.version_key == first.version_key
    assert rebuilt.metadata_sha256 != first.metadata_sha256
    adopted = w.adopt_metadata(registry, rebuilt, first.files[content.METADATA])
    assert dict(adopted.files) == dict(first.files)
    assert adopted.upsert() == first.upsert()
    assert adopted.inspected_units == 2 and adopted.verified_utc == T0
    assert w.adopt_metadata(registry, first, first.files[content.METADATA]) is first


def test_metadata_of_another_object_is_never_adopted(registry: contract.Registry) -> None:
    built = w.build_object(registry, source(), staged())
    other = w.build_object(registry, source(item_id="01SYNTHETICITEM0002"), staged())
    with pytest.raises(ContractError) as refused:
        w.adopt_metadata(registry, built, other.files[content.METADATA])
    assert refused.value.code in (ContractFailure.OBJECT_MISMATCH, ContractFailure.METADATA_INVALID)
    with pytest.raises(ContractError):
        w.adopt_metadata(registry, built, b"not metadata\n")


# --- WP-PDI-21: new bytes under the same source version ----------------------------------


def test_a_candidate_conflicts_exactly_when_the_admission_would_refuse_it() -> None:
    """The writer's pre-build check is the admission's `source_version_conflict` rule.

    Stored objects of other bytes at the same drive, item and eTag conflict; an
    earlier candidate of the same generation does too; the same bytes, or the
    same item at another eTag, never do.
    """
    from my_pa.application.project_document_content_writer import (
        _identity,
        _same_version_conflict,
    )
    from my_pa.domain.project_documents.content import ObjectIdentity

    other = "9" * 64

    def candidate(etag: str = "e", sha: str = SHA) -> w.Candidate:
        return w.Candidate(
            "Precon",
            "d1",
            "wb",
            etag,
            None,
            sha,
            "verified",
            etag,
            sha,
            T0,
            "xlsx",
            "pdi-xlsx-v1",
            None,
            "complete_for_profile",
            1,
            1,
            (),
            False,
            1,
            "none",
        )

    same = ObjectIdentity("d1", "wb", "e")
    assert _identity(candidate()) == same
    assert _same_version_conflict(candidate(), {same: {other}}, {})
    assert _same_version_conflict(candidate(), {same: {SHA, other}}, {})
    assert not _same_version_conflict(candidate(), {same: {SHA}}, {})
    assert not _same_version_conflict(candidate(), {}, {})
    assert not _same_version_conflict(candidate(etag="e2"), {same: {other}}, {})
    assert _same_version_conflict(candidate(), {}, {same: other})
    assert not _same_version_conflict(candidate(), {}, {same: SHA})


# --- WP-PDI-20e corrective 2: the admission's object bounds, at the producer ------------------


def test_the_streamed_gzip_is_byte_identical_and_refuses_past_its_bound() -> None:
    rng = random.Random(3)  # noqa: S311 - a reproducible test seed
    data = bytes(rng.randrange(97, 123) for _ in range(300_000))
    chunks = [data[i : i + 7_001] for i in range(0, len(data), 7_001)]
    assert w.deterministic_gzip_stream(chunks, max_bytes=None) == w.deterministic_gzip(data)
    assert w.deterministic_gzip_stream(chunks, max_bytes=len(data)) == w.deterministic_gzip(data)
    with pytest.raises(ContractError) as refused:
        w.deterministic_gzip_stream(iter(chunks), max_bytes=len(data) - 1)
    assert refused.value.code is ContractFailure.CONTENT_TOO_LARGE


def test_an_object_past_the_admission_bounds_is_refused_as_it_is_built(
    registry: contract.Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = w.build_object(registry, source(), staged())
    raw = gzip.decompress(built.files[content.PASSAGES])
    exact = content.ContentLimits(max_decompressed_bytes=len(raw), max_passage_rows=2)
    assert w.build_object(registry, source(), staged(), limits=exact) == built
    # The consumer's own check runs with the same bounds (a ratio only it sees).
    with pytest.raises(ContractError) as refused:
        w.build_object(
            registry,
            source(),
            staged(),
            limits=content.ContentLimits(max_ratio=1, ratio_floor_bytes=1),
        )
    assert refused.value.code is ContractFailure.CONTENT_TOO_LARGE
    # Refused while encoding, before the object is whole (never joined, never validated).
    monkeypatch.setattr(w, "validate_object", lambda *_args: None)
    monkeypatch.setattr(w, "deterministic_gzip", None)
    for limits in (
        content.ContentLimits(max_decompressed_bytes=len(raw) - 1),
        content.ContentLimits(max_passage_rows=1),
    ):
        with pytest.raises(ContractError) as refused:
            w.build_object(registry, source(), staged(), limits=limits)
        assert refused.value.code is ContractFailure.CONTENT_TOO_LARGE


def _bounded(passages: int, chars: int, gaps: tuple[str, ...] = ()) -> w.Candidate:
    return w.Candidate(
        "Team", "d1", "i1", ETAG, None, SHA, "verified", ETAG, SHA, T0, "pdf", "pdi-pdf-v1",
        None, "complete_for_profile", passages, passages, gaps, False, 1, "none",
        passages=passages, chars=chars,
    )  # fmt: skip


def test_the_writer_refuses_only_an_object_surely_past_the_bounds(
    registry: contract.Registry,
) -> None:
    rows = content.ContentLimits(max_passage_rows=10)
    assert not w.over_content_limits(_bounded(10, 100), rows)
    assert w.over_content_limits(_bounded(11, 100), rows)
    # Pending pages may be placeholders that are never published: not counted.
    assert not w.over_content_limits(_bounded(12, 100, ("pages 3-4: pending",)), rows)
    built = w.build_object(registry, source(), staged())
    raw = gzip.decompress(built.files[content.PASSAGES])
    chars = sum(len(p.text) for p in staged().passages)
    # The lower bound never passes what the built object holds.
    exact = content.ContentLimits(max_decompressed_bytes=len(raw))
    candidate = replace(_bounded(2, chars), drive_id=DRIVES["Team"], item_id="01SYNTHETICITEM0001")
    assert not w.over_content_limits(candidate, exact)
    assert w.over_content_limits(replace(candidate, chars=len(raw)), exact)


def test_the_consumer_parses_an_object_streamed_with_the_same_verdicts(
    registry: contract.Registry,
) -> None:
    built = w.build_object(registry, source(), staged())
    meta = content.metadata(built.files[content.METADATA], registry, directory=built.directory)
    gz = built.files[content.PASSAGES]
    raw = gzip.decompress(gz)
    limits = content.ContentLimits()
    expected = content.passages_from_jsonl(raw, meta, limits)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(content, "gunzip_bounded", None)  # never decompressed whole
        assert content.passages(gz, meta, limits) == expected
    assert list(content.gunzip_lines(gz, limits)) == raw.split(b"\n")[:-1]
    one_row = content.ContentLimits(max_passage_rows=1)
    for data, bounds, code in (
        (gz, one_row, ContractFailure.CONTENT_TOO_LARGE),
        (gz, content.ContentLimits(max_decompressed_bytes=len(raw) - 1, ratio_floor_bytes=1),
         ContractFailure.CONTENT_TOO_LARGE),
        (gz + b"x", limits, ContractFailure.GZIP_INVALID),
        (gz[:-9], limits, ContractFailure.GZIP_INVALID),
        (w.deterministic_gzip(raw + b"\n"), limits, ContractFailure.PASSAGE_INVALID),
    ):  # fmt: skip
        with pytest.raises(ContractError) as refused:
            content.passages(data, meta, bounds)
        assert refused.value.code is code
    # The verdicts come in the order of the whole-document parse: rows are
    # counted (a last line without its newline included) before any is parsed.
    for tail in (b"\n", b""):
        two = w.deterministic_gzip(b'{"not":"a passage"}\n{"nor":"this"}' + tail)
        with pytest.raises(ContractError) as refused:
            content.passages(two, meta, one_row)
        assert refused.value.code is ContractFailure.CONTENT_TOO_LARGE
