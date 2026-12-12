"""WP-PDI-9: the pure NAS mirror rules (PDI-PLAT-19/20).

Exclusions, collision-aware path keys, receipt validation and every binding
status of `mirror_sync.decide` / `reconcile`. Every path, eTag and digest is
SYNTHETIC.
"""

from __future__ import annotations

import json
import unicodedata
from datetime import UTC, datetime
from typing import Final

import pytest

from my_pa.domain.project_documents.mirror import BindingStatus
from my_pa.domain.project_documents.mirror_sync import (
    BINDING_METHOD,
    DEFAULT_EXCLUSIONS,
    LocalFile,
    LocalState,
    MirrorRoot,
    Receipt,
    ReceiptError,
    ReceiptRow,
    SourceItem,
    decide,
    excluded,
    parse_etag,
    parse_receipt,
    path_key,
    reconcile,
)

GUID_A: Final = "{0A0A0A0A-0000-4000-8000-00000000000A}"
GUID_B: Final = "{0B0B0B0B-0000-4000-8000-00000000000B}"
RECEIPT_AT: Final = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
QXH_1: Final = "A" * 27 + "="
QXH_2: Final = "B" * 27 + "="
VERSION: Final = "fv1_" + "1" * 64
ROOT: Final = MirrorRoot(
    drive_id="b!synthetic-drive",
    library_side="Team",
    workspace_id="work",
    library_root="Synthetic/SharePoint/Team Library",
    source_prefix="",
)


def _source(path: str = "A/file.pdf", etag: str = f"{GUID_A},3", **fields: str) -> SourceItem:
    values = {
        "drive_id": ROOT.drive_id,
        "item_id": "I-1",
        "tree_path": path,
        "source_etag": etag,
        "last_modified_utc": "2026-12-10T00:00:00Z",
        "index_admission_id": "pdadm_synthetic01",
        **fields,
    }
    return SourceItem(**values)


def _local(path: str = "A/file.pdf", qxh: str | None = QXH_1, **fields: object) -> LocalFile:
    values: dict[str, object] = {
        "path": f"{ROOT.library_root}/{path}",
        "version": VERSION,
        "size": 10,
        "state": LocalState.HASHED if qxh else LocalState.SEEN,
        "quickxorhash": qxh,
        "sha256": "c" * 64 if qxh else None,
        **fields,
    }
    return LocalFile(**values)  # type: ignore[arg-type]


def _row(path: str = "A/file.pdf", etag: str = f"{GUID_A},3", qxh: str = QXH_1, **f: object):  # type: ignore[no-untyped-def]  # noqa: ANN202
    values: dict[str, object] = {
        "path": path,
        "binding": "matched",
        "etag": etag,
        "local_hash": qxh,
        "hash_algorithm": 5,
        **f,
    }
    return ReceiptRow(**values)  # type: ignore[arg-type]


def _decide(
    *,
    source: SourceItem | None = None,
    locals_: tuple[LocalFile, ...] = (),
    rows: tuple[ReceiptRow, ...] = (),
    receipt: datetime | None = RECEIPT_AT,
    duplicate: bool = False,
) -> tuple[BindingStatus, str]:
    decision = decide(
        source or _source(),
        locals_=locals_,
        rows=rows,
        receipt_generated_utc=receipt,
        duplicate_sources=duplicate,
    )
    return decision.status, decision.reason


# --- exclusions and keys ------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "_MossAIc/index/x.tsv",
        "A/_mypa_sync_receipts/latest.jsonl",
        "_mypa_deleted/Lib/2026-12-11/x.pdf",
        "A/~$Budget.xlsx",
        "A/.~lock.Budget.xlsx#",
        "A/upload.tmp",
        "A/big.pdf.Xa1b2c.partial",
        "A/.DS_Store",
        "A/._resource",
    ],
)
def test_the_default_exclusions(path: str) -> None:
    assert excluded(path, DEFAULT_EXCLUSIONS)


@pytest.mark.parametrize(
    "path", ["A/file.pdf", "A/Shared Documents/x.pdf", "A/tmp.pdf", "A/MossAIc.pdf"]
)
def test_ordinary_documents_are_not_excluded(path: str) -> None:
    assert not excluded(path, DEFAULT_EXCLUSIONS)


def test_path_keys_fold_unicode_form_case_and_rclone_substitutes() -> None:
    nfc = unicodedata.normalize("NFC", "Café/Plan.PDF")
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    assert path_key(nfc) == path_key(nfd) == path_key("CAFÉ/plan.pdf")
    assert path_key("A/What" + chr(0xFF1F) + ".pdf") == path_key("A/What?.pdf")
    assert path_key("A/b.pdf") != path_key("A/b .pdf")


def test_etags_parse_only_in_the_sharepoint_shape() -> None:
    assert parse_etag(f"{GUID_A},12") == (GUID_A.strip("{}").lower(), 12)
    assert parse_etag(f'"{GUID_A},12"') == (GUID_A.strip("{}").lower(), 12)
    for opaque in ("fv1_" + "0" * 64, "etag-1", "", None):
        assert parse_etag(opaque) is None


# --- receipts -----------------------------------------------------------------------


def _receipt_bytes(rows: list[dict[str, object]], **header: object) -> bytes:
    head = {
        "receipt_version": "mypa-onedrive-sync-receipt-v1",
        "generated_utc": "2026-12-11T12:00:00Z",
        "listed_files": len(rows),
        "matched_files": sum(1 for r in rows if r.get("binding") == "matched"),
        "path_prefix_dropped": 0,
        **header,
    }
    lines = [json.dumps({"header": head})] + [json.dumps(row) for row in rows]
    return ("\n".join(lines) + "\n").encode()


MATCHED: Final = {
    "path": "A/file.pdf",
    "local_size": 10,
    "binding": "matched",
    "resource_id": "SYNTHETIC!1",
    "etag": f"{GUID_A},3",
    "local_hash": QXH_1,
    "local_hash_algorithm": 5,
}


def test_a_complete_receipt_parses() -> None:
    receipt = parse_receipt(_receipt_bytes([MATCHED, {"path": "B/x.pdf", "binding": "unmatched"}]))
    assert receipt.generated_utc == RECEIPT_AT
    assert receipt.listed_files == 2 and receipt.matched_files == 1
    assert receipt.rows[0] == _row(local_size=10)
    assert receipt.rows[1].binding == "unmatched" and receipt.rows[1].etag is None


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (_receipt_bytes([MATCHED])[:-1], "receipt_incomplete"),
        (_receipt_bytes([MATCHED], listed_files=2), "receipt_incomplete"),
        (_receipt_bytes([MATCHED], receipt_version="other-v1"), "receipt_version_unsupported"),
        (_receipt_bytes([MATCHED, MATCHED]), "receipt_duplicate_path"),
        (_receipt_bytes([{**MATCHED, "path": "../x.pdf"}]), "receipt_row_invalid"),
        (_receipt_bytes([{**MATCHED, "path": "/abs.pdf"}]), "receipt_row_invalid"),
        (_receipt_bytes([{**MATCHED, "binding": "guessed"}]), "receipt_row_invalid"),
        (_receipt_bytes([{**MATCHED, "etag": None}]), "receipt_row_invalid"),
        (_receipt_bytes([MATCHED], generated_utc="yesterday"), "receipt_header_invalid"),
        (b"\xff\xfe\n", "receipt_not_utf8"),
        (b'{"receipt_version": "mypa-onedrive-sync-receipt-v1"}\n', "receipt_version_unsupported"),
    ],
    ids=[
        "no_final_newline",
        "rows_short",
        "other_version",
        "duplicate_path",
        "dotdot",
        "absolute",
        "unknown_binding",
        "matched_without_etag",
        "bad_time",
        "not_utf8",
        "flat_header",
    ],
)
def test_an_incomplete_or_invalid_receipt_is_refused(data: bytes, code: str) -> None:
    with pytest.raises(ReceiptError) as raised:
        parse_receipt(data)
    assert raised.value.code == code


# --- binding decisions ----------------------------------------------------------------


def test_verified_needs_the_same_etag_and_the_same_quickxorhash() -> None:
    assert _decide(locals_=(_local(),), rows=(_row(),)) == (
        BindingStatus.VERIFIED,
        BINDING_METHOD,
    )


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        # Same eTag, other bytes: never verified.
        (
            {"locals_": (_local(qxh=QXH_2),), "rows": (_row(),)},
            (BindingStatus.CONFLICT, "same_etag_other_bytes"),
        ),
        # Another item's eTag at the mapped path.
        (
            {"locals_": (_local(),), "rows": (_row(etag=f"{GUID_B},3"),)},
            (BindingStatus.CONFLICT, "other_item_at_path"),
        ),
        (
            {"locals_": (_local(),), "rows": (_row(etag=f"{GUID_A},2"),)},
            (BindingStatus.SOURCE_AHEAD, "index_newer_than_mirror"),
        ),
        (
            {"locals_": (_local(),), "rows": (_row(etag=f"{GUID_A},4"),)},
            (BindingStatus.MIRROR_AHEAD, "mirror_newer_than_index"),
        ),
        # The receipt describes other bytes than the mirror holds now.
        (
            {"locals_": (_local(qxh=QXH_2),), "rows": (_row(etag=f"{GUID_A},2"),)},
            (BindingStatus.STALE, "receipt_not_local_bytes"),
        ),
        (
            {"locals_": (), "rows": (_row(),)},
            (BindingStatus.MISSING_LOCAL, "receipt_lists_path"),
        ),
        # The receipt is newer than the source change and does not list it.
        ({"locals_": (), "rows": ()}, (BindingStatus.MISSING_LOCAL, "not_mirrored")),
        (
            {"source": _source(last_modified_utc="2026-12-11T13:00:00Z")},
            (BindingStatus.PENDING_SYNC, "not_yet_synced"),
        ),
        ({"receipt": None}, (BindingStatus.PENDING_SYNC, "no_receipt")),
        (
            {"locals_": (_local(qxh=None),), "rows": (_row(),)},
            (BindingStatus.PENDING_SYNC, "awaiting_stable_hash"),
        ),
        (
            {"locals_": (_local(qxh=None, state=LocalState.UNSTABLE),), "rows": (_row(),)},
            (BindingStatus.PENDING_SYNC, "awaiting_stable_hash"),
        ),
        (
            {"locals_": (_local(),), "rows": (), "receipt": None},
            (BindingStatus.CANDIDATE, "no_receipt"),
        ),
        ({"locals_": (_local(),), "rows": ()}, (BindingStatus.CANDIDATE, "receipt_row_missing")),
        (
            {"locals_": (_local(),), "rows": (_row(binding="ambiguous", etag=None),)},
            (BindingStatus.CANDIDATE, "receipt_ambiguous"),
        ),
        (
            {"locals_": (_local(),), "rows": (_row(hash_algorithm=4),)},
            (BindingStatus.UNSUPPORTED, "receipt_hash_unsupported"),
        ),
        (
            {
                "locals_": (
                    _local(qxh=None, state=LocalState.UNSUPPORTED, reason="not_a_regular_file"),
                ),
                "rows": (_row(),),
            },
            (BindingStatus.UNSUPPORTED, "not_a_regular_file"),
        ),
        (
            {"locals_": (_local(), _local(path="A/FILE.pdf")), "rows": (_row(),)},
            (BindingStatus.AMBIGUOUS, "duplicate_local_paths"),
        ),
        (
            {"locals_": (_local(),), "rows": (_row(),), "duplicate": True},
            (BindingStatus.AMBIGUOUS, "duplicate_source_paths"),
        ),
        # Opaque, unordered eTags: no order is invented.
        (
            {
                "source": _source(etag="etag-new"),
                "locals_": (_local(),),
                "rows": (_row(etag="etag-old"),),
            },
            (BindingStatus.STALE, "etag_order_unknown"),
        ),
    ],
    ids=[
        "conflict_bytes",
        "conflict_identity",
        "source_ahead",
        "mirror_ahead",
        "stale",
        "missing_listed",
        "missing_not_mirrored",
        "pending_not_synced",
        "pending_no_receipt",
        "pending_hash",
        "pending_unstable",
        "candidate_no_receipt",
        "candidate_no_row",
        "candidate_ambiguous_row",
        "unsupported_hash",
        "unsupported_entry",
        "ambiguous_local",
        "ambiguous_source",
        "stale_opaque",
    ],
)
def test_every_other_case_has_its_own_status(
    kwargs: dict[str, object], expected: tuple[BindingStatus, str]
) -> None:
    assert _decide(**kwargs) == expected  # type: ignore[arg-type]


def test_a_local_token_is_never_compared_with_an_etag() -> None:
    """The receipt eTag equal to the local token proves nothing."""
    status, _ = _decide(
        source=_source(etag=VERSION), locals_=(_local(),), rows=(_row(etag="other"),)
    )
    assert status is not BindingStatus.VERIFIED


# --- reconcile ------------------------------------------------------------------------


def _receipt(*rows: ReceiptRow, dropped: int | None = 0) -> Receipt:
    return Receipt(
        generated_utc=RECEIPT_AT,
        listed_files=len(rows),
        matched_files=len(rows),
        path_prefix_dropped=dropped,
        rows=rows,
    )


def test_a_prefix_is_dropped_and_unicode_forms_map_to_one_file() -> None:
    root = MirrorRoot(**{**_root_fields(), "source_prefix": "2025/Sub"})
    nfd = unicodedata.normalize("NFD", "Café.pdf")
    source = _source(path="2025/Sub/Café.pdf")
    local = _local(path=nfd)
    outcome = reconcile(
        root, sources=[source], observations=[local], receipt=_receipt(_row(path=nfd), dropped=2)
    )
    assert [d.status for d in outcome.decisions] == [BindingStatus.VERIFIED]
    assert outcome.decisions[0].mirror_path == local.path
    assert outcome.prefix_evidence["agreeing"] == 1
    assert outcome.prefix_evidence["suggested_prefix_segments"] == 2
    assert outcome.prefix_evidence["receipt_prefix_dropped"] == 2


def test_a_source_outside_the_registered_prefix_is_unsupported() -> None:
    root = MirrorRoot(**{**_root_fields(), "source_prefix": "2025/Sub"})
    outcome = reconcile(
        root, sources=[_source(path="2024/Other/x.pdf")], observations=[], receipt=_receipt()
    )
    assert outcome.decisions[0].status is BindingStatus.UNSUPPORTED


def test_case_collisions_are_ambiguous_and_unmapped_local_files_are_counted() -> None:
    sources = [
        _source(path="A/Dup.pdf", item_id="I-1"),
        _source(path="A/dup.pdf", item_id="I-2"),
    ]
    outcome = reconcile(
        ROOT,
        sources=sources,
        observations=[_local(path="A/Dup.pdf"), _local(path="Z/extra.pdf")],
        receipt=_receipt(_row(path="A/Dup.pdf")),
    )
    assert {d.status for d in outcome.decisions} == {BindingStatus.AMBIGUOUS}
    assert outcome.local_unmapped == 1
    assert outcome.local_files == 2


def test_excluded_receipt_rows_bind_nothing() -> None:
    outcome = reconcile(
        ROOT,
        sources=[_source(path="_MossAIc/index/x.tsv")],
        observations=[_local(path="_MossAIc/index/x.tsv")],
        receipt=_receipt(_row(path="_MossAIc/index/x.tsv")),
    )
    assert outcome.decisions[0].status is BindingStatus.CANDIDATE


def _root_fields() -> dict[str, object]:
    return {
        "drive_id": ROOT.drive_id,
        "library_side": ROOT.library_side,
        "workspace_id": ROOT.workspace_id,
        "library_root": ROOT.library_root,
        "source_prefix": ROOT.source_prefix,
    }


# --- corrective cycle 1 (review L4, L5) ------------------------------------------------


def test_a_receipt_of_another_length_than_the_mirror_is_stale_not_conflict() -> None:
    """Same eTag, other bytes: the NAS copy lags the client when the lengths differ."""
    assert _decide(locals_=(_local(qxh=QXH_2, size=10),), rows=(_row(local_size=12),)) == (
        BindingStatus.STALE,
        "receipt_newer_than_local",
    )
    # Same receipt length, other bytes: a real conflict.
    assert _decide(locals_=(_local(qxh=QXH_2, size=10),), rows=(_row(local_size=10),)) == (
        BindingStatus.CONFLICT,
        "same_etag_other_bytes",
    )


@pytest.mark.parametrize(
    ("prefix_form", "path_form"), [("NFD", "NFC"), ("NFC", "NFD"), ("NFD", "NFD")]
)
def test_a_prefix_is_dropped_by_components_in_any_unicode_form(
    prefix_form: str, path_form: str
) -> None:
    """Never sliced by character count: NFD and NFC spell `é` in 2 and 1 code points."""
    prefix = unicodedata.normalize(prefix_form, "Caf\u00e9 \u00c9t\u00e9/Sub")  # type: ignore[arg-type]
    tree = unicodedata.normalize(path_form, "Caf\u00e9 \u00c9t\u00e9/Sub/A/file.pdf")  # type: ignore[arg-type]
    root = MirrorRoot(**{**_root_fields(), "source_prefix": prefix})
    outcome = reconcile(
        root, sources=[_source(path=tree)], observations=[_local()], receipt=_receipt(_row())
    )
    assert [(d.status, d.mirror_path) for d in outcome.decisions] == [
        (BindingStatus.VERIFIED, _local().path)
    ]
