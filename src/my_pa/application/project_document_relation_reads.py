"""WP-PDI-5: the `project_documents.family` and `project_documents.related` pages.

Called by `ProjectDocumentReads` after it resolved the project natively (owned,
registered) and, for an item subject, required the item to exist and not be
withheld. This module owns only the relation half: which stored rows a caller
may see, their status *now*, and their payload.

**Query-time guard** (PDI-PLAT-17, PLAT-20). Stored rows are derived and may
lag their sources; every page re-checks, independent of any later pass:

* a document endpoint is *current* only when the WP-PDI-3 current guard still
  serves that exact eTag (active INDEX head, `current` presence, no
  withholding); a withheld (revoked, out of scope, producer-withheld) or
  unknown other endpoint hides the whole row, current or historical;
* a row with captured-passage evidence needs CONTENT enabled for the project
  (else it is never read) and each document endpoint's captured content still
  current at that eTag (a lost binding or replaced object makes it stale);
* a `duplicate_bytes` row needs each digest still evidenced (a `verified`
  binding with that SHA-256 at that eTag, or the current CONTENT object's);
* a native record endpoint is shown only when its kind is admitted for this
  caller (the WP-CITE `KIND_READS` rule, before any row is read), it resolves
  to a citation, and it is still current *in this project* (the source
  registry's own Project): a record now in another project, or gone, hides the
  row, so no other project's record is disclosed or counted; a changed version
  makes it stale;
* an entity endpoint is current while it is still one of the project's known
  parties.

A live (`candidate` / `verified`) row failing a check is answered `stale` with
the reason; `current_only` (default) drops stale rows. Rejected and stale rows
are served only when asked for (`statuses`). Hidden rows are never counted. A
cursor names the last row shown, or, after a bounded scan (`scan_bounded`), the
last row scanned: a relation position is its opaque id and rank, and a member
page never reads a withheld item, so no cursor names a hidden document.

A family is resolved, and its key shown, only through a member the caller may
see (not withheld; passage-based only while CONTENT is enabled): a family with
none is `not_found`, exactly as an unknown id.

Nothing here writes; a document never becomes an approval (`authority`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError, SafeDetail
from my_pa.contracts.ports import ProjectDocumentRelationRepository
from my_pa.domain.common.citation import cite
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.project_documents.citation import cited_file
from my_pa.domain.project_documents.reads import (
    Eligibility,
    EvidenceKind,
    ReadCursor,
    encode_cursor,
    safe_web_url,
)
from my_pa.domain.project_documents.relations import (
    AUTHORITY,
    NATIVE_ID_KINDS,
    RULES_VERSION,
    CurrentDocument,
    Endpoint,
    EndpointKind,
    RelationMethod,
    RelationState,
    RelationStatus,
    RelationType,
    StoredMember,
    StoredRelation,
    relation_readiness,
)

__all__ = [
    "MAX_FAMILIES",
    "MAX_SCAN_ROWS",
    "NOT_BUILT",
    "NativeAccess",
    "RelationPages",
    "encoder",
    "member_position",
    "native_kinds",
    "refuse_cursor_without_pages",
    "related_position",
]

NOT_BUILT: Final = "relations_not_built"
#: Rows read per store round trip, and at most this many per call (bounded scan).
ROW_BATCH: Final = 200
MAX_SCAN_ROWS: Final = 4000
#: An item subject reports at most this many of its families.
MAX_FAMILIES: Final = 10
#: Members read per family for its summary (conflicts, revision order).
SUMMARY_MEMBERS: Final = 200
_LIVE: Final = (RelationStatus.CANDIDATE.value, RelationStatus.VERIFIED.value)
_DEFAULT_STATUSES: Final = _LIVE
#: The evidence keys a read may show (never a quote).
_SHOWN: Final = (
    "side",
    "end_side",
    "passage",
    "locator",
    "start",
    "end",
    "segment",
    "algorithm",
    "source_basis",
    "target_basis",
    "identifier_kind",
    "family_key_kind",
    "revision",
    "source_format",
    "target_format",
)


@dataclass(frozen=True, slots=True)
class NativeAccess:
    """Which native endpoint kinds this caller may be shown, and how to cite them.

    `kinds`: the endpoint kinds whose record id kind the caller may read
    (`application.citations.admitted_kinds`); `cite`: each id's citation or
    `None` (not citable to this caller: the row is hidden).
    """

    kinds: frozenset[EndpointKind]
    cite: Callable[[Sequence[str]], Mapping[str, str | None] | None]


def native_kinds(admitted: frozenset[IdKind], *, notes_readable: bool) -> frozenset[EndpointKind]:
    """The native endpoint kinds a caller may be shown.

    A kind is shown when the caller may read its record id kind (`admitted`, the
    WP-CITE `KIND_READS` rule); a meeting note is cited by its meeting, but it is
    shown only when the caller may also read meeting notes (`notes_readable`:
    `meetings.notes.versions`), never on `meetings.read` alone.
    """
    kinds = {kind for kind, id_kind in NATIVE_ID_KINDS.items() if id_kind in admitted}
    if not notes_readable:
        kinds.discard(EndpointKind.MEETING_NOTE)
    return frozenset(kinds)


def _shown(evidence: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    return [{key: ref[key] for key in _SHOWN if key in ref} for ref in evidence]


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


@dataclass(slots=True)
class _Facts:
    current: dict[tuple[str, str], CurrentDocument]
    withheld: set[tuple[str, str]]
    content: set[tuple[str, str, str]]
    digests: set[tuple[str, str, str, str]]
    natives: dict[EndpointKind, dict[str, str]]
    parties: set[str] | None
    citations: Mapping[str, str | None]


class RelationPages:
    """Family and related pages for one invocation (one Principal, one project)."""

    def __init__(
        self,
        repository: ProjectDocumentRelationRepository,
        *,
        principal_id: str,
        project_id: str,
        content_enabled: bool,
        native: NativeAccess | None,
        hidden: Callable[[str, str, str | None], bool] | None = None,
    ) -> None:
        self._repository = repository
        self._principal = principal_id
        self._project = project_id
        self._content = content_enabled
        self._native = native
        # WP-PDI-14 cc1 (F2): the association policy's `hides`. A hidden
        # (`unrelated`) document version is treated exactly like a withheld
        # one: no row, member, endpoint, summary count, revision label,
        # conflict or family id is computed from it.
        self._hidden = hidden

    def _is_hidden(self, drive_id: str, item_id: str, version: str | None) -> bool:
        return self._hidden is not None and self._hidden(drive_id, item_id, version)

    def readiness(self) -> tuple[str, dict[str, object]]:
        state = self._repository.relation_state(self._principal, self._project)
        readiness = relation_readiness(state)
        block: dict[str, object] = {
            "readiness": readiness,
            "rules_version": RULES_VERSION,
            "last_success_utc": None if state is None else _iso(state.last_success_at),
            "last_outcome": None if state is None else state.last_outcome,
            "derived_rules_version": None if state is None else state.rules_version,
            "documents": None if state is None else state.documents,
            "relations": None if state is None else state.relations,
            "memberships": None if state is None else state.memberships,
            "truncated": None if state is None else state.truncated,
            "generation": None if state is None else state.input_digest,
            **self._sweep(state),
        }
        return readiness, block

    def _sweep(self, state: RelationState | None) -> dict[str, object]:
        """WP-PDI-24 (additive): whether the last sweep is complete, and what it settled.

        `ready` serves the stored rows while a sweep resumes; `sweep` says whether
        every current version and native record was read under these inputs
        (`complete`) or a sweep is still `resuming` (then `documents` above counts
        the versions it settled so far, `truncated` is true and `generation` is the
        sweep's digest). The totals are counted only while a sweep resumes.
        """
        if state is None or state.last_success_at is None:
            return {
                "sweep": None,
                "documents_settled": None,
                "native_records_settled": None,
                "documents_total": None,
                "native_records_total": None,
            }
        settled = (state.documents, state.native_records)
        totals: tuple[int, int] | tuple[int | None, int | None] = settled
        if state.truncated:
            counted = self._repository.current_totals(self._principal, self._project)
            totals = (None, None) if counted is None else counted
        return {
            "sweep": "resuming" if state.truncated else "complete",
            "documents_settled": settled[0],
            "native_records_settled": settled[1],
            "documents_total": totals[0],
            "native_records_total": totals[1],
        }

    # --- the guard's facts -----------------------------------------------------------

    def _facts(self, endpoints: Sequence[Endpoint], rows_content: bool) -> _Facts:
        repository: ProjectDocumentRelationRepository = self._repository
        principal, project = self._principal, self._project
        documents = [e for e in endpoints if e.kind is EndpointKind.DOCUMENT]
        keys = {(e.drive_id or "", e.item_id or "") for e in documents}
        natives: dict[EndpointKind, dict[str, str]] = {}
        ids: list[str] = []
        parties: set[str] | None = None
        for endpoint in endpoints:
            if endpoint.kind in (EndpointKind.DOCUMENT, EndpointKind.ROLE):
                continue
            if endpoint.record_id is not None:
                ids.append(endpoint.record_id)
            if endpoint.kind is EndpointKind.ENTITY:
                if parties is None:
                    parties = repository.known_party_ids(principal, project)
            else:
                natives.setdefault(endpoint.kind, {})
        for kind in list(natives):
            wanted = [e.record_id for e in endpoints if e.kind is kind and e.record_id]
            natives[kind] = repository.native_versions(principal, project, kind, wanted)
        citations: Mapping[str, str | None] = {}
        if ids and self._native is not None:
            citations = self._native.cite(sorted(set(ids))) or {}
        digests = {
            (e.drive_id or "", e.item_id or "", e.version or "", e.digest)
            for e in documents
            if e.digest
        }
        return _Facts(
            current=repository.current_versions(principal, project, keys) if keys else {},
            withheld=repository.withheld_items(principal, project, keys) if keys else set(),
            content=repository.content_versions(principal, project, keys)
            if keys and rows_content
            else set(),
            digests=repository.digest_holds(principal, project, digests) if digests else set(),
            natives=natives,
            parties=parties,
            citations=citations,
        )

    @staticmethod
    def _document_current(facts: _Facts, endpoint: Endpoint) -> bool:
        found = facts.current.get((endpoint.drive_id or "", endpoint.item_id or ""))
        return found is not None and found.source_etag == endpoint.version

    def _endpoint_state(self, facts: _Facts, endpoint: Endpoint) -> str | None:
        """`None`: hidden; `""`: current; otherwise the stale reason."""
        kind = endpoint.kind
        if kind is EndpointKind.ROLE:
            return ""
        if kind is EndpointKind.DOCUMENT:
            if (endpoint.drive_id or "", endpoint.item_id or "") in facts.withheld:
                return None
            if self._is_hidden(endpoint.drive_id or "", endpoint.item_id or "", endpoint.version):
                return None
            return "" if self._document_current(facts, endpoint) else "endpoint_version_changed"
        if facts.citations.get(endpoint.record_id or "") is None:
            return None
        if kind is EndpointKind.ENTITY:
            return "" if endpoint.record_id in (facts.parties or set()) else "party_not_current"
        versions = facts.natives.get(kind, {})
        if endpoint.record_id not in versions:
            return None  # gone, or now another project's record: never disclosed
        if versions[endpoint.record_id or ""] != endpoint.version:
            return "native_version_changed"
        return ""

    # --- payloads ----------------------------------------------------------------------

    def _document_payload(self, facts: _Facts, endpoint: Endpoint) -> dict[str, object]:
        found = facts.current.get((endpoint.drive_id or "", endpoint.item_id or ""))
        current = found is not None and found.source_etag == endpoint.version
        name = None if found is None else found.name
        web_url = None if found is None else safe_web_url(found.web_url)
        return {
            "kind": EndpointKind.DOCUMENT.value,
            "drive_id": endpoint.drive_id,
            "item_id": endpoint.item_id,
            "source_etag": endpoint.version,
            "current_source_etag": None if found is None else found.source_etag,
            "name": name,
            "library": None if found is None else found.library,
            "web_url": web_url,
            "observed_modified_utc": None if found is None else found.modified_utc,
            "current_eligibility": (
                Eligibility.CURRENT_EXACT_VERSION if current else Eligibility.HISTORICAL
            ).value,
            **cited_file(
                web_url=web_url,
                drive_id=endpoint.drive_id or "",
                item_id=endpoint.item_id or "",
                name=name,
            ),
        }

    def _endpoint_payload(self, facts: _Facts, endpoint: Endpoint) -> dict[str, object]:
        if endpoint.kind is EndpointKind.DOCUMENT:
            return self._document_payload(facts, endpoint)
        if endpoint.kind is EndpointKind.ROLE:
            return {
                "kind": EndpointKind.ROLE.value,
                "role": endpoint.record_id,
                "inside_subject_document": True,
                "is_distinct_file": False,
            }
        id_kind = NATIVE_ID_KINDS.get(endpoint.kind)
        return {
            "kind": endpoint.kind.value,
            "record_id": endpoint.record_id,
            "record_id_kind": None if id_kind is None else id_kind.value,
            "version": endpoint.version,
            "citation": (said := facts.citations.get(endpoint.record_id or "")),
            "citation_tag": None if said is None else cite(endpoint.record_id or "", said),
            "project_id": None if endpoint.kind is EndpointKind.ENTITY else self._project,
        }

    def _target_kinds(self) -> list[str]:
        kinds = {EndpointKind.DOCUMENT.value, EndpointKind.ROLE.value}
        if self._native is not None:
            kinds |= {kind.value for kind in self._native.kinds}
        return sorted(kinds)

    def _relation_state(self, facts: _Facts, row: StoredRelation) -> tuple[str, str] | None:
        """`(effective status, reason)`, or `None` when the row is hidden."""
        reasons: list[str] = []
        for endpoint in (row.source, row.target):
            state = self._endpoint_state(facts, endpoint)
            if state is None:
                return None
            if state:
                reasons.append(state)
            if endpoint.kind is EndpointKind.DOCUMENT:
                key = (endpoint.drive_id or "", endpoint.item_id or "", endpoint.version or "")
                if row.content_basis and key not in facts.content:
                    reasons.append("content_not_current")
                if (
                    row.relation_type == RelationType.DUPLICATE_BYTES.value
                    and (*key, endpoint.digest) not in facts.digests
                ):
                    reasons.append("digest_not_evidenced")
        if row.status in _LIVE and reasons:
            return RelationStatus.STALE.value, reasons[0]
        return row.status, row.status_reason

    # --- related -------------------------------------------------------------------------

    def related(
        self,
        *,
        drive_id: str,
        item_id: str,
        direction: str,
        relation_types: Sequence[str] | None,
        statuses: Sequence[str] | None,
        current_only: bool,
        limit: int,
        after: tuple[int, int, str] | None,
        cursor: Callable[[tuple[int, int, str]], str],
    ) -> dict[str, object]:
        wanted = set(statuses or _DEFAULT_STATUSES)
        stored = set(wanted)
        if RelationStatus.STALE.value in wanted:
            stored |= set(_LIVE)
        visible: list[tuple[tuple[int, int, str], dict[str, object]]] = []
        scanned = 0
        bounded = False
        position = after
        while True:
            rows = self._repository.relation_page(
                self._principal,
                self._project,
                drive_id,
                item_id,
                direction=direction,
                relation_types=relation_types,
                stored_statuses=sorted(stored),
                target_kinds=self._target_kinds(),
                content=self._content,
                after=position,
                limit=ROW_BATCH,
            )
            scanned += len(rows)
            endpoints = [e for _, _, row in rows for e in (row.source, row.target)]
            facts = self._facts(endpoints, any(row.content_basis for _, _, row in rows))
            for rank, inverse, row in rows:
                position = (rank, inverse, row.relation_id)
                found = self._relation_state(facts, row)
                if found is None:
                    continue
                effective, reason = found
                if effective not in wanted:
                    continue
                if current_only and effective == RelationStatus.STALE.value:
                    continue
                outgoing = row.source.drive_id == drive_id and row.source.item_id == item_id
                subject, other = (row.source, row.target) if outgoing else (row.target, row.source)
                visible.append(
                    (
                        position,
                        {
                            "relation_id": row.relation_id,
                            "relation_type": row.relation_type,
                            "direction": "outgoing" if outgoing else "incoming",
                            "status": effective,
                            "stored_status": row.status,
                            "status_reason": reason,
                            "method": row.method,
                            "derivation": "model_hint"
                            if row.method == RelationMethod.MODEL_HINT.value
                            else "deterministic",
                            "rules_version": row.rules_version,
                            "confidence": row.confidence,
                            "family_id": row.family_id,
                            "evidence_currency": "historical"
                            if effective == RelationStatus.STALE.value
                            else "current",
                            "evidence_kind": (
                                EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED
                                if row.content_basis
                                else EvidenceKind.INDEXED_METADATA
                            ).value,
                            "evidence": _shown(row.evidence),
                            "subject": {
                                "drive_id": subject.drive_id,
                                "item_id": subject.item_id,
                                "source_etag": subject.version,
                            },
                            "other": self._endpoint_payload(facts, other),
                            "authority": AUTHORITY,
                            "derived_utc": _iso(row.derived_at),
                            "status_since_utc": _iso(row.status_since),
                        },
                    )
                )
                if len(visible) > limit:
                    break
            if len(visible) > limit or len(rows) < ROW_BATCH:
                break
            if scanned >= MAX_SCAN_ROWS:
                bounded = True
                break
        page = visible[:limit]
        next_cursor = _next_cursor(visible, limit, bounded, position, cursor)
        return {
            "related": [payload for _, payload in page],
            "explanation": "matched" if page else "no_match",
            "warnings": ["scan_bounded"] if bounded else [],
            "next_cursor": next_cursor,
        }

    # --- family --------------------------------------------------------------------------

    def family_ids(
        self, family_id: str | None, drive_id: str | None, item_id: str | None
    ) -> list[str]:
        repository = self._repository
        if family_id is not None:
            # Resolved only through a member the caller may see: a family whose every
            # member is withheld (or passage-based while CONTENT is off) is exactly as
            # unknown as an id never issued, so hashing a guessed identifier into a
            # family id discloses nothing.
            if not repository.family_keys(
                self._principal, self._project, [family_id], content=self._content
            ) or not self._has_visible_member(family_id):
                raise NotFoundError(SafeDetail.FAMILY_ID)
            return [family_id]
        found = repository.family_ids_of_item(
            self._principal, self._project, drive_id or "", item_id or "", content=self._content
        )
        if self._hidden is not None:
            found = [fid for fid in found if self._has_visible_member(fid)]
        return found[:MAX_FAMILIES]

    def _has_visible_member(self, family_id: str) -> bool:
        """Whether any member of `family_id` (any status) is neither withheld nor hidden.

        Without an association policy the stored keys' guard already decided
        it. A scan that reaches `MAX_SCAN_ROWS` without a visible member answers
        `False`: unknown, never disclosed.
        """
        if self._hidden is None:
            return True
        statuses = [*_LIVE, RelationStatus.REJECTED.value, RelationStatus.STALE.value]
        position: tuple[str, int, str, str, str] | None = None
        scanned = 0
        while scanned < MAX_SCAN_ROWS:
            rows = self._repository.member_page(
                self._principal,
                self._project,
                [family_id],
                statuses=statuses,
                content=self._content,
                after=position,
                limit=ROW_BATCH,
            )
            if not rows:
                return False
            scanned += len(rows)
            facts = self._member_facts([member for _, member in rows])
            for rank, member in rows:
                if self._member_state(facts, member) is not None:
                    return True
                position = (
                    member.family_id,
                    rank,
                    member.drive_id,
                    member.item_id,
                    member.source_etag,
                )
            if len(rows) < ROW_BATCH:
                return False
        return False

    def _member_state(self, facts: _Facts, member: StoredMember) -> tuple[str, str] | None:
        key = (member.drive_id, member.item_id)
        if key in facts.withheld:
            return None
        if self._is_hidden(member.drive_id, member.item_id, member.source_etag):
            return None
        endpoint = Endpoint(
            kind=EndpointKind.DOCUMENT,
            drive_id=member.drive_id,
            item_id=member.item_id,
            version=member.source_etag,
        )
        reason = ""
        if not self._document_current(facts, endpoint):
            reason = "endpoint_version_changed"
        elif member.content_basis and (*key, member.source_etag) not in facts.content:
            reason = "content_not_current"
        if member.status in _LIVE and reason:
            return RelationStatus.STALE.value, reason
        return member.status, member.status_reason

    def _member_facts(self, members: Sequence[StoredMember]) -> _Facts:
        return self._facts(
            [
                Endpoint(
                    kind=EndpointKind.DOCUMENT,
                    drive_id=m.drive_id,
                    item_id=m.item_id,
                    version=m.source_etag,
                )
                for m in members
            ],
            any(m.content_basis for m in members),
        )

    def _summary(self, family_id: str, key: tuple[str, str]) -> dict[str, object]:
        rows = self._repository.member_page(
            self._principal,
            self._project,
            [family_id],
            statuses=list(_LIVE),
            content=self._content,
            after=None,
            limit=SUMMARY_MEMBERS + 1,
        )
        members = [member for _, member in rows[:SUMMARY_MEMBERS]]
        facts = self._member_facts([member for _, member in rows])
        # Truncated only by a member the caller may see (a hidden one is not counted).
        truncated = any(
            self._member_state(facts, member) is not None for _, member in rows[SUMMARY_MEMBERS:]
        )
        current: list[StoredMember] = []
        for member in members:
            state = self._member_state(facts, member)
            if state is not None and state[0] in _LIVE:
                current.append(member)
        by_revision: dict[str, set[tuple[str, str]]] = {}
        for member in current:
            if member.revision is not None:
                by_revision.setdefault(member.revision, set()).add(
                    (member.drive_id, member.item_id)
                )
        conflicts: list[dict[str, object]] = [
            {"kind": "same_revision_label_distinct_items", "revision": revision}
            for revision, found in sorted(by_revision.items())
            if len(found) > 1
        ]
        if any(member.conflict for member in current):
            conflicts.append({"kind": "competing_identifiers"})
        labels = sorted(by_revision)
        ordered = (
            sorted(labels, key=int)
            if labels and all(label.isdigit() for label in labels)
            else (
                labels
                if labels and all(len(label) == 1 and label.isalpha() for label in labels)
                else None
            )
        )
        return {
            "family_id": family_id,
            "key": {"kind": key[0], "value": key[1]},
            "current_members": len(current),
            "members_truncated": truncated,
            "revision_labels": ordered if ordered is not None else labels,
            "revision_order": "label_order"
            if ordered is not None and len(labels) > 1
            else "unknown",
            "conflicts": conflicts,
            "uncertainty": "competing_candidates" if conflicts else None,
            "latest": None,
            "controlling": None,
            "authority": AUTHORITY,
        }

    def family(
        self,
        family_ids: Sequence[str],
        *,
        include_history: bool,
        limit: int,
        after: tuple[str, int, str, str, str] | None,
        cursor: Callable[[tuple[str, int, str, str, str]], str],
    ) -> dict[str, object]:
        keys = self._repository.family_keys(
            self._principal, self._project, family_ids, content=self._content
        )
        # `family_ids` already kept only families with a visible member.
        families = [self._summary(fid, keys[fid]) for fid in family_ids if fid in keys]
        statuses = [*_LIVE, RelationStatus.REJECTED.value]
        if include_history:
            statuses.append(RelationStatus.STALE.value)
        visible: list[tuple[tuple[str, int, str, str, str], dict[str, object]]] = []
        position = after
        scanned = 0
        bounded = False
        while family_ids:
            rows = self._repository.member_page(
                self._principal,
                self._project,
                family_ids,
                statuses=statuses,
                content=self._content,
                after=position,
                limit=ROW_BATCH,
            )
            scanned += len(rows)
            facts = self._member_facts([m for _, m in rows])
            for rank, member in rows:
                position = (
                    member.family_id,
                    rank,
                    member.drive_id,
                    member.item_id,
                    member.source_etag,
                )
                state = self._member_state(facts, member)
                if state is None:
                    continue
                effective, reason = state
                if effective == RelationStatus.STALE.value and not include_history:
                    continue
                endpoint = Endpoint(
                    kind=EndpointKind.DOCUMENT,
                    drive_id=member.drive_id,
                    item_id=member.item_id,
                    version=member.source_etag,
                )
                document = self._document_payload(facts, endpoint)
                visible.append(
                    (
                        position,
                        {
                            **document,
                            "family_id": member.family_id,
                            "membership": {
                                "status": effective,
                                "stored_status": member.status,
                                "reason": reason,
                                "basis": member.basis,
                                "conflict": member.conflict,
                                "evidence": _shown(member.evidence),
                                "rules_version": member.rules_version,
                            },
                            "logical_revision": None
                            if member.revision is None
                            else {"value": member.revision, "basis": member.revision_basis},
                            "observation": {
                                "source_etag": member.source_etag,
                                "observed_modified_utc": document["observed_modified_utc"],
                                "file_modified_is_not_issue_date": True,
                            },
                            "formal_issue": "unknown",
                            "approval": AUTHORITY,
                            "execution": "unknown",
                            "evidence_currency": "historical"
                            if effective == RelationStatus.STALE.value
                            else "current",
                            "evidence_kind": (
                                EvidenceKind.SOURCE_PASSAGE_AS_CAPTURED
                                if member.content_basis
                                else EvidenceKind.INDEXED_METADATA
                            ).value,
                        },
                    )
                )
                if len(visible) > limit:
                    break
            if len(visible) > limit or len(rows) < ROW_BATCH:
                break
            if scanned >= MAX_SCAN_ROWS:
                bounded = True
                break
        page = visible[:limit]
        next_cursor = _next_cursor(visible, limit, bounded, position, cursor)
        return {
            "families": families,
            "members": [payload for _, payload in page],
            "explanation": "matched" if page else ("no_family" if not families else "no_match"),
            "warnings": ["scan_bounded"] if bounded else [],
            "next_cursor": next_cursor,
        }


def _next_cursor[P](
    visible: Sequence[tuple[P, object]],
    limit: int,
    bounded: bool,
    position: P | None,
    cursor: Callable[[P], str],
) -> str | None:
    """The continuation: after the last row shown when the page is full, else (a
    bounded scan) after the last row scanned, so the caller can continue past
    rows it may not see. A scanned position never names a withheld item: member
    pages never read one, and a relation position holds only its opaque id."""
    if len(visible) > limit:
        return cursor(visible[limit - 1][0])
    if bounded and position is not None:
        return cursor(position)
    return None


def related_position(position: tuple[object, ...]) -> tuple[int, int, str]:
    rank, inverse, relation_id = position
    if not (isinstance(rank, int) and isinstance(inverse, int) and isinstance(relation_id, str)):
        raise InvalidRequestError(SafeDetail.CURSOR)
    return rank, inverse, relation_id


def member_position(position: tuple[object, ...]) -> tuple[str, int, str, str, str]:
    family_id, rank, drive_id, item_id, etag = position
    if not (
        isinstance(family_id, str)
        and isinstance(rank, int)
        and isinstance(drive_id, str)
        and isinstance(item_id, str)
        and isinstance(etag, str)
    ):
        raise InvalidRequestError(SafeDetail.CURSOR)
    return family_id, rank, drive_id, item_id, etag


def encoder(binding: str, scope: str) -> Callable[[tuple[str | int, ...]], str]:
    def encode(position: tuple[str | int, ...]) -> str:
        return encode_cursor(ReadCursor(binding, scope, position))

    return encode


def refuse_cursor_without_pages() -> None:
    """A cursor for relations never built names no page this server issued."""
    raise ConflictError(SafeDetail.CURSOR)
