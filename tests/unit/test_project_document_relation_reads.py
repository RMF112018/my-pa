"""WP-PDI-5 review cycle 2: the relation read's query-time guard, reason by reason.

A fake `ProjectDocumentRelationRepository` holds the stored rows and the guard's
facts, so each stale reason, the hidden cases, paging and the bounded-scan
cursor are isolated from every other check. Every id here is SYNTHETIC.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final

import pytest

from my_pa.application import project_document_relation_reads as module
from my_pa.application.errors import NotFoundError
from my_pa.application.project_document_relation_reads import NativeAccess, RelationPages
from my_pa.contracts.ports import ProjectDocumentRelationRepository
from my_pa.domain.project_documents.relations import (
    CurrentDocument,
    Endpoint,
    EndpointKind,
    RelationState,
    StoredMember,
    StoredRelation,
)

PRINCIPAL: Final = "prn_relationreads0001"
PROJECT: Final = "prj_relationreads0001"
NOW: Final = datetime(2026, 12, 13, tzinfo=UTC)
D: Final = "drive-team"
TASK: Final = "tsk_" + "1" * 32
ENTITY: Final = "ent_" + "2" * 32
FAMILY: Final = "fam_" + "3" * 32


def document(item: str, etag: str, digest: str | None = None) -> Endpoint:
    return Endpoint(EndpointKind.DOCUMENT, D, item, etag, digest=digest)


def row(
    relation_id: str,
    source: Endpoint,
    target: Endpoint,
    *,
    relation_type: str = "references_document",
    content_basis: bool = False,
    status: str = "candidate",
) -> StoredRelation:
    return StoredRelation(
        relation_id=relation_id,
        relation_type=relation_type,
        method="exact_file_name",
        rules_version="pdi-relations-v1",
        status=status,
        status_reason="r",
        confidence=0.5,
        source=source,
        target=target,
        family_id=None,
        content_basis=content_basis,
        evidence=(),
        derived_at=NOW,
        status_since=NOW,
    )


def member(item: str, etag: str, *, content_basis: bool = False) -> StoredMember:
    return StoredMember(
        family_id=FAMILY,
        key_kind="drawing_number",
        key_value="E101",
        drive_id=D,
        item_id=item,
        source_etag=etag,
        rules_version="pdi-relations-v1",
        status="candidate",
        status_reason="name_identifier",
        basis="name_identifier",
        conflict=False,
        content_basis=content_basis,
        revision=None,
        revision_basis=None,
        evidence=(),
        derived_at=NOW,
        status_since=NOW,
    )


@dataclass
class Fake(ProjectDocumentRelationRepository):
    rows: list[StoredRelation] = field(default_factory=list)
    members: list[StoredMember] = field(default_factory=list)
    current: dict[str, str] = field(default_factory=dict)  # item -> current eTag
    withheld: set[str] = field(default_factory=set)
    content: set[tuple[str, str]] = field(default_factory=set)  # (item, eTag)
    digests: set[tuple[str, str, str]] = field(default_factory=set)  # (item, eTag, sha)
    natives: dict[str, str] = field(default_factory=dict)  # record id -> version
    parties: set[str] = field(default_factory=set)
    pages: int = 0

    def relation_state(self, principal_id: str, project_id: str) -> RelationState | None:
        return RelationState(PROJECT, 1, 0, NOW, "derived", NOW, "pdi-relations-v1", "a" * 64,
                             1, 0, len(self.rows), len(self.members), False)  # fmt: skip

    def relation_page(
        self,
        principal_id: str,
        project_id: str,
        drive_id: str,
        item_id: str,
        *,
        direction: str,
        relation_types: Sequence[str] | None,
        stored_statuses: Sequence[str],
        target_kinds: Sequence[str],
        content: bool,
        after: tuple[int, int, str] | None,
        limit: int,
    ) -> list[tuple[int, int, StoredRelation]]:
        self.pages += 1
        found = [
            (1, 50, r)
            for r in sorted(self.rows, key=lambda r: r.relation_id)
            if r.status in stored_statuses
            and (content or not r.content_basis)
            and (r.target.kind.value in target_kinds or r.target.kind is EndpointKind.DOCUMENT)
            and (after is None or (1, 50, r.relation_id) > after)
        ]
        return found[:limit]

    def family_ids_of_item(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str, *, content: bool
    ) -> list[str]:
        return sorted({m.family_id for m in self._visible(content) if m.item_id == item_id})

    def _visible(self, content: bool) -> list[StoredMember]:
        return [
            m
            for m in self.members
            if m.item_id not in self.withheld and (content or not m.content_basis)
        ]

    def family_keys(
        self, principal_id: str, project_id: str, family_ids: Sequence[str], *, content: bool
    ) -> dict[str, tuple[str, str]]:
        return {
            m.family_id: (m.key_kind, m.key_value)
            for m in self._visible(content)
            if m.family_id in family_ids
        }

    def member_page(
        self,
        principal_id: str,
        project_id: str,
        family_ids: Sequence[str],
        *,
        statuses: Sequence[str],
        content: bool,
        after: tuple[str, int, str, str, str] | None,
        limit: int,
    ) -> list[tuple[int, StoredMember]]:
        found = [
            (1, m)
            for m in sorted(self._visible(content), key=lambda m: (m.item_id, m.source_etag))
            if m.status in statuses
            and (after is None or (m.family_id, 1, m.drive_id, m.item_id, m.source_etag) > after)
        ]
        return found[:limit]

    def current_versions(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], CurrentDocument]:
        return {
            (d, i): CurrentDocument(d, i, self.current[i], "Team", f"{i}.pdf", None, None, "pub")
            for d, i in keys
            if i in self.current
        }

    def withheld_items(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        return {(d, i) for d, i in keys if i in self.withheld or i not in self.current}

    def content_versions(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str, str]]:
        return {(D, i, e) for i, e in self.content}

    def digest_holds(
        self, principal_id: str, project_id: str, keys: Iterable[tuple[str, str, str, str]]
    ) -> set[tuple[str, str, str, str]]:
        return {k for k in keys if (k[1], k[2], k[3]) in self.digests}

    def native_versions(
        self, principal_id: str, project_id: str, kind: EndpointKind, record_ids: Sequence[str]
    ) -> dict[str, str]:
        return {r: self.natives[r] for r in record_ids if r in self.natives}

    def known_party_ids(self, principal_id: str, project_id: str) -> set[str]:
        return set(self.parties)


def cite(ids: Sequence[str]) -> Mapping[str, str | None]:
    return {record_id: f"[{record_id} | x]" for record_id in ids}


def pages(fake: Fake, *, content: bool = True, kinds: Iterable[EndpointKind] = ()) -> RelationPages:
    return RelationPages(
        fake,
        principal_id=PRINCIPAL,
        project_id=PROJECT,
        content_enabled=content,
        native=NativeAccess(frozenset(kinds), cite),
    )


def related(fake: Fake, *, limit: int = 25, after: Any = None, **options: Any) -> dict[str, Any]:  # noqa: ANN401
    return pages(fake, **options).related(
        drive_id=D,
        item_id="A",
        direction="both",
        relation_types=None,
        statuses=["candidate", "verified", "rejected", "stale"],
        current_only=False,
        limit=limit,
        after=after,
        cursor=lambda position: "|".join(map(str, position)),
    )


def only(result: Mapping[str, Any]) -> tuple[str, str]:
    (payload,) = result["related"]
    return payload["status"], payload["status_reason"]


def base(**changes: Any) -> Fake:  # noqa: ANN401
    fake = Fake(current={"A": "eA", "B": "eB"}, content={("A", "eA"), ("B", "eB")})
    return replace(fake, **changes)


# --- each stale reason alone -------------------------------------------------------------------


def test_a_current_metadata_row_is_live() -> None:
    fake = base(rows=[row("rel_1", document("A", "eA"), document("B", "eB"))])
    assert only(related(fake)) == ("candidate", "r")


def test_metadata_only_etag_change_is_stale() -> None:
    """No passage evidence: only the eTag check can catch the change."""
    fake = base(
        rows=[row("rel_1", document("A", "eA"), document("B", "eB"))],
        current={"A": "eA", "B": "eB2"},
    )
    assert only(related(fake)) == ("stale", "endpoint_version_changed")


def test_content_not_current_alone() -> None:
    fake = base(
        rows=[row("rel_1", document("A", "eA"), document("B", "eB"), content_basis=True)],
        content={("A", "eA")},
    )
    assert only(related(fake)) == ("stale", "content_not_current")


def test_digest_not_evidenced_alone() -> None:
    sha = "c" * 64
    duplicate = row(
        "rel_1",
        document("A", "eA", sha),
        document("B", "eB", sha),
        relation_type="duplicate_bytes",
        status="verified",
    )
    held = base(rows=[duplicate], digests={("A", "eA", sha), ("B", "eB", sha)})
    assert only(related(held)) == ("verified", "r")
    lost = base(rows=[duplicate], digests={("A", "eA", sha)})
    assert only(related(lost)) == ("stale", "digest_not_evidenced")


def test_native_version_changed_alone() -> None:
    task = Endpoint(EndpointKind.TASK, version="3", record_id=TASK)
    fake = base(rows=[row("rel_1", document("A", "eA"), task)], natives={TASK: "4"})
    assert only(related(fake, kinds=[EndpointKind.TASK])) == ("stale", "native_version_changed")


def test_party_not_current_alone() -> None:
    party = Endpoint(EndpointKind.ENTITY, record_id=ENTITY)
    fake = base(rows=[row("rel_1", document("A", "eA"), party)], parties=set())
    assert only(related(fake, kinds=[EndpointKind.ENTITY])) == ("stale", "party_not_current")
    known = replace(fake, parties={ENTITY})
    assert only(related(known, kinds=[EndpointKind.ENTITY])) == ("candidate", "r")


def test_a_gone_or_ungranted_native_is_hidden_not_stale() -> None:
    task = Endpoint(EndpointKind.TASK, version="3", record_id=TASK)
    fake = base(rows=[row("rel_1", document("A", "eA"), task)], natives={})
    assert related(fake, kinds=[EndpointKind.TASK])["related"] == []
    granted = replace(fake, natives={TASK: "3"})
    assert related(granted, kinds=[])["related"] == []


# --- paging and the bounded scan ---------------------------------------------------------------


def test_pages_follow_the_order_without_gaps_or_repeats() -> None:
    fake = base(rows=[row(f"rel_{n}", document("A", "eA"), document("B", "eB")) for n in range(7)])
    seen: list[str] = []
    after = None
    while True:
        page = related(fake, limit=3, after=after)
        seen.extend(p["relation_id"] for p in page["related"])
        if page["next_cursor"] is None:
            break
        rank, inverse, relation_id = page["next_cursor"].split("|")
        after = (int(rank), int(inverse), relation_id)
    assert seen == sorted(f"rel_{n}" for n in range(7))


def test_a_bounded_scan_returns_a_cursor_past_hidden_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "ROW_BATCH", 2)
    monkeypatch.setattr(module, "MAX_SCAN_ROWS", 4)
    hidden = [row(f"rel_{n}", document("A", "eA"), document("W", "eW")) for n in range(5)]
    shown = row("rel_9", document("A", "eA"), document("B", "eB"))
    fake = base(rows=[*hidden, shown], withheld={"W"})
    first = related(fake)
    assert first["related"] == []
    assert first["warnings"] == ["scan_bounded"]
    assert first["next_cursor"] == "1|50|rel_3"
    second = related(fake, after=(1, 50, "rel_3"))
    assert [p["relation_id"] for p in second["related"]] == ["rel_9"]


# --- families (review cycle 2, MAJOR-1) --------------------------------------------------------


def test_a_family_of_withheld_members_is_not_found_like_an_unknown_id() -> None:
    fake = base(members=[member("A", "eA")])
    assert pages(fake).family_ids(FAMILY, None, None) == [FAMILY]
    hidden = replace(fake, withheld={"A"})
    errors = []
    for family_id in (FAMILY, "fam_" + "4" * 32):
        with pytest.raises(NotFoundError) as caught:
            pages(hidden).family_ids(family_id, None, None)
        errors.append((type(caught.value), caught.value.safe_details, str(caught.value)))
    assert errors[0] == errors[1]


def test_a_content_based_family_is_hidden_while_content_is_off() -> None:
    fake = base(members=[member("A", "eA", content_basis=True)])
    assert pages(fake).family_ids(FAMILY, None, None) == [FAMILY]
    with pytest.raises(NotFoundError):
        pages(fake, content=False).family_ids(FAMILY, None, None)
    assert pages(fake, content=False).family_ids(None, D, "A") == []


def test_the_summary_counts_visible_members_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "SUMMARY_MEMBERS", 1)
    fake = base(members=[member("A", "eA"), member("W", "eW")], withheld={"W"})
    result = pages(fake).family(
        [FAMILY], include_history=False, limit=25, after=None, cursor=lambda p: str(p)
    )
    (summary,) = result["families"]
    assert summary["key"] == {"kind": "drawing_number", "value": "E101"}
    assert summary["members_truncated"] is False
    assert [m["item_id"] for m in result["members"]] == ["A"]


def test_readiness_says_whether_the_sweep_is_complete() -> None:
    """WP-PDI-24 (additive keys): `ready` serves rows mid-sweep; `sweep` tells."""
    _, block = pages(Fake()).readiness()
    assert block["sweep"] == "complete"
    assert block["documents_settled"] == block["documents_total"] == 1

    @dataclass
    class Resuming(Fake):
        def relation_state(self, principal_id: str, project_id: str) -> RelationState | None:
            return RelationState(PROJECT, 2, 0, NOW, "resuming", NOW, "pdi-relations-v1",
                                 "a" * 64, 40, 0, 3, 1, True)  # fmt: skip

        def current_totals(self, principal_id: str, project_id: str) -> tuple[int, int]:
            return 100, 7

    readiness, block = pages(Resuming()).readiness()
    assert readiness == "ready"
    assert block["sweep"] == "resuming"
    assert (block["documents_settled"], block["documents_total"]) == (40, 100)
    assert (block["native_records_settled"], block["native_records_total"]) == (0, 7)
