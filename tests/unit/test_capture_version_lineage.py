"""Exercise the native Capture chain with in-memory read ports."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import Mock

from my_pa.application.capture_version_lineage import capture_version_lineage
from my_pa.domain.capture.version import CaptureContent, CaptureVersion, ProcessingPolicy
from my_pa.domain.common.classification import Classification
from my_pa.domain.lineage.backfill import CaptureVersionPin

_OWNER = "prn_12345678"
_ROOT = "cap_12345678"
_PROJECT = "prj_12345678"
_FIRST = "capver_12345678"
_SECOND = "capver_12345679"


class CaptureLineageTest(TestCase):
    def setUp(self) -> None:
        at = datetime(2026, 1, 1, tzinfo=UTC)
        self.first = CaptureVersion(
            version_id=_FIRST,
            capture_id=_ROOT,
            version_number=1,
            supersedes_version_id=None,
            content=CaptureContent("original"),
            owner_principal_id=_OWNER,
            classification=Classification.SYNTHETIC_TEST,
            processing_policy=ProcessingPolicy.LOCAL_ONLY,
            idempotency_key="first",
            correlation_id="corr_12345678",
            audit_id="audit_12345678",
            server_received_at=at,
            accepted_at=at,
            recorded_at=at,
            project_id=_PROJECT,
        )
        self.second = replace(
            self.first,
            version_id=_SECOND,
            version_number=2,
            supersedes_version_id=_FIRST,
            content=CaptureContent("corrected"),
            idempotency_key="second",
        )
        self.pin = CaptureVersionPin(_SECOND, _ROOT, 2, self.second.content.digest)
        self.rows = {_FIRST: self.first, _SECOND: self.second}
        self.captures = Mock()
        self.captures.version.side_effect = self._read
        self.lineage = Mock()
        self.lineage.archived_capture_roots.return_value = frozenset()
        self.lineage.restricted_capture_roots.return_value = frozenset()

    def _read(
        self, capture_id: str, *, version_id: str, principal_id: str
    ) -> CaptureVersion | None:
        self.assertEqual((capture_id, principal_id), (_ROOT, _OWNER))
        return self.rows.get(version_id)

    def _resolve(self) -> tuple[CaptureVersionPin, ...] | None:
        return capture_version_lineage(
            self.captures, self.lineage, self.pin, principal_id=_OWNER, project_id=_PROJECT, limit=2
        )

    def test_exact_history_and_superseded_pin(self) -> None:
        first = CaptureVersionPin(_FIRST, _ROOT, 1, self.first.content.digest)
        self.assertEqual(self._resolve(), (self.pin, first))
        self.pin = first
        self.assertEqual(self._resolve(), (first,))

    def test_budget_checked_before_read(self) -> None:
        self.pin = replace(self.pin, version_number=3)
        self.assertIsNone(self._resolve())
        self.captures.version.assert_not_called()

    def test_restricted_or_archived_root_prevents_content_reads(self) -> None:
        for port in (self.lineage.restricted_capture_roots, self.lineage.archived_capture_roots):
            port.return_value = frozenset({_ROOT})
            self.assertIsNone(self._resolve())
            port.return_value = frozenset()
        self.captures.version.assert_not_called()

    def test_digest_mismatch_stops_before_predecessor(self) -> None:
        self.pin = replace(self.pin, content_sha256=self.first.content.digest)
        self.assertIsNone(self._resolve())
        self.captures.version.assert_called_once_with(
            _ROOT, version_id=_SECOND, principal_id=_OWNER
        )

    def test_cycle_stops_before_repeated_read(self) -> None:
        self.rows[_SECOND] = replace(self.second, supersedes_version_id=_SECOND)
        self.assertIsNone(self._resolve())
        self.assertEqual(self.captures.version.call_count, 1)

    def test_gap_withholds_entire_chain(self) -> None:
        del self.rows[_FIRST]
        self.assertIsNone(self._resolve())

    def test_wrong_or_restricted_predecessor_withholds_entire_chain(self) -> None:
        for row in (
            replace(self.first, version_id=_SECOND),
            replace(self.first, owner_principal_id="prn_98765432"),
            replace(self.first, capture_id="cap_98765432"),
            replace(self.first, project_id=None),
            replace(self.first, classification=Classification.RESTRICTED_LOCAL),
            replace(self.first, version_number=2, supersedes_version_id=_SECOND),
        ):
            self.rows[_FIRST] = row
            self.assertIsNone(self._resolve())
