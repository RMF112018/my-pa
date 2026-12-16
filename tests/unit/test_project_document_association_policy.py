"""WP-PDI-14: the one association policy point, over a fake read repository.

Screening drops `unrelated` and counts it once, labels are counted, the
ranking hook breaks score ties by authority (reference classes last), paths
are read only when a path rule exists, and the logs carry counts only.
Every id here is SYNTHETIC.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Final, cast

import pytest

from my_pa.application.project_document_association_policy import AssociationPolicy
from my_pa.contracts.ports import ProjectDocumentReadRepository
from my_pa.domain.project_documents.association import (
    AssociationClass,
    AssociationRecord,
    Authority,
    DecidedBy,
    Scope,
    Target,
    record_id_for,
    slot_key,
    validate,
)
from my_pa.domain.project_documents.authority_scope import request_scope

PROJECT: Final = "prj_assocpolicy0001"
DRIVE: Final = "b!synthetic"
T0: Final = datetime(2026, 12, 14, tzinfo=UTC)


def _record(
    item: str | None,
    klass: AssociationClass,
    authority: Authority,
    *,
    prefix: str | None = None,
    authority_scope: tuple[str, ...] = (),
) -> AssociationRecord:
    scope = Scope.PATH_RULE if prefix else Scope.ITEM
    decided_by = DecidedBy.RULE if prefix else DecidedBy.OWNER
    target = Target(scope, DRIVE, item, None, prefix)
    slot = slot_key(PROJECT, decided_by, target)
    return validate(
        AssociationRecord(
            record_id=record_id_for(slot, None, T0),
            project_id=PROJECT,
            target=target,
            association_class=klass,
            authority=authority,
            authority_qualifier=None,
            other_projects=(),
            decided_by=decided_by,
            actor_id="synthetic",
            decided_at=T0,
            supersedes=None,
            authority_scope=authority_scope,
        )
    )


class _Repository:
    def __init__(
        self,
        records: list[AssociationRecord],
        paths: dict[str, str],
        versions: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self.records = records
        self.paths = paths
        self.versions = versions or {}
        self.path_calls = 0
        self.version_calls = 0
        self.head_calls = 0

    def version_paths(
        self, principal_id: str, project_id: str, refs: list[tuple[str, str, str]]
    ) -> dict[tuple[str, str, str], str]:
        self.version_calls += 1
        return {ref: self.versions[ref[1:]] for ref in refs if ref[1:] in self.versions}

    def association_heads(
        self, principal_id: str, project_id: str, keys: object
    ) -> list[AssociationRecord]:
        self.head_calls += 1
        return list(self.records)

    def item_paths(
        self, principal_id: str, project_id: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], str]:
        self.path_calls += 1
        return {key: self.paths[key[1]] for key in keys if key[1] in self.paths}


def _policy(repository: _Repository) -> AssociationPolicy:
    return AssociationPolicy(
        cast(ProjectDocumentReadRepository, repository), principal_id="prn_x", project_id=PROJECT
    )


def _hits(*items: tuple[str, float]) -> list[dict[str, Any]]:
    return [{"item": item, "score": score} for item, score in items]


def _ref(hit: dict[str, Any]) -> tuple[str, str, str | None, str | None]:
    return (DRIVE, hit["item"], f"etag-{hit['item']}", None)


def test_screen_drops_unrelated_once_and_counts_labels() -> None:
    repository = _Repository(
        [
            _record("U", AssociationClass.UNRELATED, Authority.NONE),
            _record("X", AssociationClass.EXTERNAL_REFERENCE, Authority.REFERENCE_ONLY),
        ],
        {},
    )
    policy = _policy(repository)
    hits = _hits(("U", 1.0), ("X", 1.0), ("P", 1.0), ("U", 0.5))
    kept = policy.screen(hits, _ref)
    assert [hit["item"] for hit, _ in kept] == ["X", "P"]
    assert policy.excluded == 1 and policy.labelled == 1
    assert policy.block() == {
        "version": "pdi-association-v3",
        "excluded_unrelated": 1,
        "labelled": 1,
        "request_scope": {
            "vocabulary": "pdi-authority-scope-v2",
            "areas": ["unknown"],
            "possible_areas": [],
            "basis": [],
        },
    }
    # No path rule: no path is read.
    assert repository.path_calls == 0
    assert policy.admit(DRIVE, "U", "etag-U") is None
    admitted = policy.admit(DRIVE, "P", "etag-P")
    assert admitted is not None and admitted.defaulted


def test_the_ranking_hook_breaks_score_ties_by_authority() -> None:
    repository = _Repository(
        [
            _record("C", AssociationClass.PRIMARY, Authority.CONTROLLING),
            _record("R", AssociationClass.RELATED, Authority.SUPPORTING),
            _record("N", AssociationClass.PRIMARY, Authority.NONE),
        ],
        {},
    )
    policy = _policy(repository)
    hits = _hits(("R", 2.0), ("N", 2.0), ("D", 2.0), ("C", 2.0), ("LOW", 1.0))
    ordered = policy.order(policy.screen(hits, _ref), lambda hit: hit["score"])
    assert [hit["item"] for hit, _ in ordered] == ["C", "D", "N", "R", "LOW"]
    # A higher score still wins over authority.
    hits = _hits(("R", 3.0), ("C", 2.0))
    ordered = policy.order(policy.screen(hits, _ref), lambda hit: hit["score"])
    assert [hit["item"] for hit, _ in ordered] == ["R", "C"]


def test_a_path_rule_reads_the_current_path_once_per_item() -> None:
    repository = _Repository(
        [_record(None, AssociationClass.UNRELATED, Authority.NONE, prefix="Team/Other")],
        {"A": "Team/Other/a.pdf", "B": "Team/Own/b.pdf"},
    )
    policy = _policy(repository)
    kept = policy.screen(_hits(("A", 1.0), ("B", 1.0), ("A", 0.5)), _ref)
    assert [hit["item"] for hit, _ in kept] == ["B"]
    assert repository.path_calls == 1


def test_each_version_is_judged_at_its_own_path() -> None:
    """WP-PDI-16 (N3): a moved file's old version keeps the path rule of its old path."""
    repository = _Repository(
        [_record(None, AssociationClass.UNRELATED, Authority.NONE, prefix="Team/Other")],
        {"A": "Team/Own/a.pdf"},
        {("A", "etag-old"): "Team/Other/a.pdf", ("A", "etag-A"): "Team/Own/a.pdf"},
    )
    policy = _policy(repository)
    old = (DRIVE, "A", "etag-old", None)
    now = (DRIVE, "A", "etag-A", None)
    kept = policy.screen([old, now], lambda ref: ref)
    assert [ref for ref, _ in kept] == [now]
    # One batched version-path read for both versions; the current path is not needed.
    assert (repository.version_calls, repository.path_calls) == (1, 0)


def test_the_log_is_counts_only(caplog: pytest.LogCaptureFixture) -> None:
    repository = _Repository([_record("U", AssociationClass.UNRELATED, Authority.NONE)], {})
    policy = _policy(repository)
    policy.screen(_hits(("U", 1.0)), _ref)
    with caplog.at_level(logging.INFO, logger="my_pa.pdi.association"):
        policy.log_counts("search")
    text = " ".join(record.getMessage() for record in caplog.records)
    assert DRIVE not in text and "etag-U" not in text and PROJECT not in text


@pytest.mark.parametrize(
    ("query", "expected"),
    [("dewatering wells", "controlling"), ("structural steel", "supporting")],
)
def test_a_repeated_lookup_keeps_the_contextual_authority(query: str, expected: str) -> None:
    """WP-PDI-18 corrective cycle 1 (M16): the second lookup of a version comes
    from the policy's cache and is served under the call's request scope too."""
    scoped = _record(
        "RAP", AssociationClass.PRIMARY, Authority.CONTROLLING, authority_scope=("dewatering",)
    )
    repository = _Repository([scoped], {})
    policy = AssociationPolicy(
        cast(ProjectDocumentReadRepository, repository),
        principal_id="prn_x",
        project_id=PROJECT,
        request=request_scope(query),
    )
    first = policy.effective(DRIVE, "RAP", "etag-RAP")
    second = policy.effective(DRIVE, "RAP", "etag-RAP")
    assert repository.head_calls == 1  # the second came from the cache
    assert first.contextual_authority.value == second.contextual_authority.value == expected
