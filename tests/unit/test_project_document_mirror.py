"""PDI-PLAT-24 (WP-PDI-3): mirrored-original availability, against a fake mirror.

The NAS mirror tables arrive with WP-PDI-9; here the pure decision
(`domain.project_documents.mirror`) is proved directly, and the read's use of
the narrow mirror port against a fake in
`tests/database/test_project_document_reads.py`. Every value is SYNTHETIC.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from my_pa.domain.project_documents.mirror import (
    BindingStatus,
    MirrorBinding,
    MirrorCoverage,
    MirrorStatus,
    mirror_block,
    mirror_coverage_block,
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
BOUND = MirrorBinding(
    status=BindingStatus.VERIFIED,
    workspace_id="mcp",
    path="Mirror/TST/Team/Bids/Electrical bid leveling.pdf",
    local_version="fv1_synthetic",
    sha256="a" * 64,
    source_etag="etag-e1",
    observed_utc=NOW - timedelta(hours=1),
)
LOCATING = frozenset(
    {"workspace_id", "path", "local_version", "sha256", "source_etag", "resolve_with"}
)


def _block(**overrides: object) -> dict[str, object]:
    arguments: dict[str, object] = {
        "registered": True,
        "binding": BOUND,
        "withheld": False,
        "current_etag": "etag-e1",
        "requested_etag": None,
        "file_read_granted": True,
    }
    arguments.update(overrides)
    return mirror_block(**arguments)  # type: ignore[arg-type]


def test_an_available_original_resolves_through_the_existing_file_path() -> None:
    block = _block()
    assert block["status"] == "available"
    assert block["binding_status"] == "verified"
    assert block["is_live_source_read"] is False
    assert block["source_etag"] == "etag-e1"
    assert block["resolve_with"] == {
        "capability": "files.download.begin",
        "arguments": {
            "workspace_id": "mcp",
            "path": BOUND.path,
            "expected_version": "fv1_synthetic",
        },
    }
    assert not str(block["path"]).startswith("/")
    assert "ticket" not in str(block) and "token" not in str(block)
    # The current version asked for by its eTag is the same answer.
    assert _block(requested_etag="etag-e1")["status"] == "available"


@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({"registered": False}, MirrorStatus.MIRROR_NOT_REGISTERED),
        ({"registered": False, "binding": None}, MirrorStatus.MIRROR_NOT_REGISTERED),
        ({"withheld": True}, MirrorStatus.REVOKED),
        ({"withheld": True, "registered": False}, MirrorStatus.REVOKED),
        ({"binding": None}, MirrorStatus.UNBOUND),
        ({"binding": replace(BOUND, status=BindingStatus.MISSING_LOCAL)}, MirrorStatus.MISSING),
        ({"binding": replace(BOUND, status=BindingStatus.SOURCE_AHEAD)}, MirrorStatus.CHANGED),
        ({"binding": replace(BOUND, status=BindingStatus.REVOKED)}, MirrorStatus.REVOKED),
        # WP-PDI-9: every other non-verified status is unbound, never available.
        *[
            ({"binding": replace(BOUND, status=status)}, MirrorStatus.UNBOUND)
            for status in BindingStatus
            if status
            not in (
                BindingStatus.VERIFIED,
                BindingStatus.MISSING_LOCAL,
                BindingStatus.SOURCE_AHEAD,
                BindingStatus.REVOKED,
            )
        ],
        # The current eTag moved on since the mirror bound its bytes.
        ({"current_etag": "etag-e1b"}, MirrorStatus.CHANGED),
        # The mirrored file changed on disk since binding.
        ({"binding": replace(BOUND, unchanged_since_binding=False)}, MirrorStatus.CHANGED),
        # An older version asked for: the mirror holds only the current one.
        (
            {"current_etag": "etag-e1", "requested_etag": "etag-e0"},
            MirrorStatus.HISTORICAL_ORIGINAL_UNAVAILABLE,
        ),
        ({"file_read_granted": False}, MirrorStatus.RESTRICTED),
    ],
)
def test_every_unavailable_original_has_an_explicit_status_and_no_locator(
    overrides: dict[str, object], status: MirrorStatus
) -> None:
    block = _block(**overrides)
    assert block["status"] == status.value
    assert block["is_live_source_read"] is False
    assert LOCATING.isdisjoint(block)


def test_a_withheld_restricted_or_unregistered_block_discloses_no_binding() -> None:
    for overrides in ({"withheld": True}, {"file_read_granted": False}, {"registered": False}):
        assert _block(**overrides)["binding_status"] is None
    assert _block(binding=replace(BOUND, status=BindingStatus.CONFLICT))["binding_status"] == (
        "conflict"
    )


def test_coverage_reports_counts_sync_and_freshness_only_when_registered() -> None:
    none = mirror_coverage_block(registered=False, coverage=None, now=NOW)
    assert none["readiness"] == "mirror_not_registered"
    assert none["verified"] is None and none["sync_age_seconds"] is None
    coverage = MirrorCoverage(
        verified=7,
        unbound=1,
        conflicting=1,
        missing=2,
        last_sync_observed_utc=NOW - timedelta(minutes=5),
    )
    block = mirror_coverage_block(registered=True, coverage=coverage, now=NOW)
    assert block == {
        "readiness": "registered",
        "verified": 7,
        "unbound": 1,
        "conflicting": 1,
        "missing": 2,
        "by_status": {},
        "libraries": [],
        "library_detail": "restricted",
        "missing_coverage": [],
        "evidence_basis": "sync_receipt_etag_and_quickxorhash",
        "last_sync_observed_utc": (NOW - timedelta(minutes=5)).isoformat(),
        "sync_age_seconds": 300,
        "is_live_source_read": False,
    }
    # Registered but never observed: counts, no freshness.
    unseen = mirror_coverage_block(
        registered=True, coverage=replace(coverage, last_sync_observed_utc=None), now=NOW
    )
    assert unseen["sync_age_seconds"] is None and unseen["verified"] == 7


@pytest.mark.parametrize(
    "overrides",
    [
        {"binding": None},
        {"binding": replace(BOUND, status=BindingStatus.MISSING_LOCAL)},
        {"binding": replace(BOUND, status=BindingStatus.CONFLICT)},
        {"current_etag": "etag-e1b"},
        {"current_etag": "etag-e1", "requested_etag": "etag-e0"},
        {},
    ],
)
def test_without_the_file_read_nothing_about_the_binding_is_disclosed(
    overrides: dict[str, object],
) -> None:
    """`restricted` comes before every binding, file and version check."""
    block = _block(file_read_granted=False, **overrides)
    assert block["status"] == "restricted"
    assert block["binding_status"] is None
    assert LOCATING.isdisjoint(block)


# --- corrective cycle 1 (review M1, L2) ------------------------------------------------


@pytest.mark.parametrize(
    ("requested", "status"),
    [(None, "changed"), ("etag-e1", "historical_original_unavailable")],
)
def test_an_item_no_longer_in_the_active_index_is_never_available(
    requested: str | None, status: str
) -> None:
    """A still-`verified` binding of an item that left the INDEX resolves nothing."""
    block = _block(current_etag=None, requested_etag=requested)
    assert block["status"] == status
    assert "resolve_with" not in block and "path" not in block


LIBRARY_DETAIL = {
    "drive_id": "b!synthetic",
    "library_side": "Team",
    "library": "Synthetic Team Library",
    "receipt": {"state": "accepted", "code": None},
    "prefix_evidence": {"agreeing": 3},
    "failure_code": None,
    "index_admission_id": "pdadm_synthetic01",
}
MISSING = (
    {"library_side": "Shared", "drive_id": "b!synthetic-shared", "reason": "mirror_not_registered"},
    {"library_side": "Precon", "drive_id": "b!synthetic-precon", "reason": "mirror_not_registered"},
)


def test_library_detail_needs_the_file_read_and_aggregates_do_not() -> None:
    coverage = MirrorCoverage(
        verified=3,
        unbound=1,
        conflicting=0,
        missing=0,
        last_sync_observed_utc=None,
        by_status={"verified": 3, "candidate": 1},
        libraries=(LIBRARY_DETAIL,),
        missing_coverage=MISSING,
    )
    granted = mirror_coverage_block(
        registered=True, coverage=coverage, now=NOW, file_read_granted=True
    )
    assert granted["library_detail"] == "available"
    assert granted["libraries"] == [LIBRARY_DETAIL]
    assert granted["missing_coverage"] == [dict(entry) for entry in MISSING]
    ungated = mirror_coverage_block(registered=True, coverage=coverage, now=NOW)
    assert ungated["library_detail"] == "restricted"
    assert ungated["libraries"] == []
    assert ungated["missing_coverage"] == [{"reason": "mirror_not_registered", "count": 2}]
    assert ungated["by_status"] == granted["by_status"] == {"candidate": 1, "verified": 3}
    assert ungated["verified"] == 3
    text = repr(ungated)
    assert "b!synthetic" not in text and "Synthetic Team Library" not in text
