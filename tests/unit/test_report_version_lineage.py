"""Exercise exact report association checks at the repository boundary."""

from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from my_pa.application.report_version_lineage import matches_report_association
from my_pa.domain.reports.values import ReportAssociation
from my_pa.domain.reports.vocabulary import (
    AssociationTargetKind,
    AssociationVerification,
    LifecycleState,
)


class TestReportLink(TestCase):
    def setUp(self) -> None:
        self.link = ReportAssociation(
            AssociationTargetKind.PROJECT, "project", "about", AssociationVerification.VERIFIED
        )
        self.store = Mock(spec_set=["read_version", "resolve_association_targets"])
        self.row = SimpleNamespace(
            root=SimpleNamespace(report_id="r", lifecycle_state=LifecycleState.ACTIVE),
            version=SimpleNamespace(
                report_id="r", version_id="v1", manifest_sha256="a" * 64, content_id="c"
            ),
            content_id="c",
            content=SimpleNamespace(decoded_sha256="b" * 64, materialized=True),
            associations=(self.link,),
        )
        self.store.read_version.return_value = self.row
        self.target = (self.link.target_kind, self.link.target_ref)
        self.store.resolve_association_targets.return_value = frozenset({self.target})

    def check(self, version: str = "v1", ordinal: int = 0) -> bool:
        return matches_report_association(
            self.store,
            principal_id="p",
            report_id="r",
            version_id=version,
            manifest_sha256="a" * 64,
            decoded_sha256="b" * 64,
            ordinal=ordinal,
            association=self.link,
        )

    def test_exact_version_and_principal(self) -> None:
        self.assertTrue(self.check())
        self.store.read_version.assert_called_once_with("r", principal_id="p", version_id="v1")
        self.store.resolve_association_targets.assert_called_once_with(
            (self.target,), principal_id="p"
        )

    def test_unverified_blob(self) -> None:
        self.row.content.materialized = False
        self.assertFalse(self.check())
        self.store.resolve_association_targets.assert_not_called()

    def test_no_default_or_negative_ordinal(self) -> None:
        self.assertFalse(self.check(version=""))
        self.assertFalse(self.check(ordinal=-1))
        self.store.read_version.assert_not_called()

    def test_missing_or_other_version(self) -> None:
        self.assertFalse(self.check(version="v2"))
        self.store.read_version.return_value = None
        self.assertFalse(self.check())
        self.store.resolve_association_targets.assert_not_called()

    def test_lifecycle_filter(self) -> None:
        for state in (LifecycleState.ARCHIVED, LifecycleState.TRASHED):
            self.row.root.lifecycle_state = state
            self.assertFalse(self.check())
        self.store.resolve_association_targets.assert_not_called()

    def test_manifest_content_and_parent(self) -> None:
        for row, key in (
            (self.row.version, "manifest_sha256"),
            (self.row.version, "content_id"),
            (self.row.content, "decoded_sha256"),
            (self.row.version, "report_id"),
            (self.row.root, "report_id"),
        ):
            prior = getattr(row, key)
            setattr(row, key, "other")
            self.assertFalse(self.check())
            setattr(row, key, prior)
        self.store.resolve_association_targets.assert_not_called()

    def test_ordinal_and_exact_recorded_association(self) -> None:
        self.assertFalse(self.check(ordinal=1))
        self.row.associations = (replace(self.link, target_version_ref="another"),)
        self.assertFalse(self.check())
        self.store.resolve_association_targets.assert_not_called()

    def test_asserted_only(self) -> None:
        self.link = replace(self.link, verification=AssociationVerification.ASSERTED)
        self.assertFalse(self.check())
        self.store.read_version.assert_not_called()

    def test_unresolved_target(self) -> None:
        self.store.resolve_association_targets.return_value = frozenset()
        self.assertFalse(self.check())

    def test_read_error_propagates(self) -> None:
        self.store.read_version.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            self.check()
