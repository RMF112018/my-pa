"""Exercise the application read with the native note row shape."""

from __future__ import annotations

from dataclasses import dataclass, replace
from unittest import TestCase
from unittest.mock import Mock, call

from my_pa.application.meeting_note_lineage import NoteRevision, verified_note_lineage
from my_pa.domain.meeting.model import note_content_sha256


@dataclass(frozen=True)
class _Row:
    meeting_id: str
    note_version_id: str
    version_number: int
    supersedes_note_version_id: str | None
    body: str
    content_sha256: str


class TestNoteLineage(TestCase):
    def setUp(self) -> None:
        self.first = _Row("m", "a", 1, None, "A\n", note_content_sha256("A\n"))
        self.second = _Row("m", "b", 2, "a", "B", note_content_sha256("B"))
        self.store = Mock(spec_set=["read_note_version"])

    def resolve(self, *rows: _Row | None, limit: int = 2) -> tuple[NoteRevision, ...] | None:
        self.store.read_note_version.side_effect = rows
        return verified_note_lineage(
            self.store,
            principal_id="p",
            meeting_id="m",
            note_version_id="b",
            expected_sha256=self.second.content_sha256,
            max_versions=limit,
        )

    def test_exact_historical_revision_and_predecessor(self) -> None:
        self.assertEqual(
            self.resolve(self.second, self.first),
            (
                NoteRevision("b", 2, self.second.content_sha256),
                NoteRevision("a", 1, self.first.content_sha256),
            ),
        )
        self.assertEqual(
            self.store.read_note_version.call_args_list,
            [call("p", "m", "b"), call("p", "m", "a")],
        )

    def test_unknown_never_returns_a_prefix(self) -> None:
        self.assertIsNone(self.resolve(None))
        self.assertIsNone(self.resolve(self.second, None))

    def test_mismatched_revision_or_meeting(self) -> None:
        self.assertIsNone(self.resolve(replace(self.second, meeting_id="other")))
        self.assertIsNone(self.resolve(replace(self.second, note_version_id="other")))
        self.assertIsNone(self.resolve(self.second, replace(self.first, meeting_id="other")))

    def test_bad_pin_or_changed_bytes(self) -> None:
        other = replace(self.second, body="C", content_sha256=note_content_sha256("C"))
        self.assertIsNone(self.resolve(other))
        self.assertIsNone(self.resolve(replace(self.second, body="C")))
        self.assertIsNone(self.resolve(self.second, replace(self.first, body="A")))

    def test_broken_links_and_ordinal_gaps(self) -> None:
        self.assertIsNone(self.resolve(replace(self.second, supersedes_note_version_id=None)))
        self.assertIsNone(self.resolve(self.second, replace(self.first, version_number=2)))
        self.assertIsNone(self.resolve(self.second, replace(self.first, version_number=0)))
        self.assertIsNone(self.resolve(replace(self.second, version_number=1)))

    def test_cycle_stops_before_repeated_lookup(self) -> None:
        self.assertIsNone(self.resolve(replace(self.second, supersedes_note_version_id="b")))
        self.store.read_note_version.assert_called_once_with("p", "m", "b")

    def test_insufficient_budget_stops_at_pin(self) -> None:
        self.assertIsNone(self.resolve(self.second, limit=1))
        self.store.read_note_version.assert_called_once_with("p", "m", "b")

    def test_invalid_budget_never_reads(self) -> None:
        with self.assertRaises(ValueError):
            self.resolve(limit=0)
        self.store.read_note_version.assert_not_called()
