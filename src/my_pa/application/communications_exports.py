"""The store and the original exports of a range, side by side (`export_ledger`).

Read-only, inside the caller's unit of work. The caller brings the exports it has read,
parsed by the ingestion parser, each with the moment by which its publication receipt proves
it was readable. An export this store holds needs no receipt: its own clocks count.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from my_pa.application.communications_ingest import (
    ParsedPublication,
    communications_source_ids,
    coverage_facts,
)
from my_pa.application.communications_rederive import read_whole
from my_pa.contracts.ports import (
    CommunicationMessageRecord,
    CommunicationSearchQuery,
    EvidenceUnavailableError,
    FileWorkspaceStore,
    UnitOfWork,
)
from my_pa.domain.communications.availability import Eligibility, SnapshotClocks, eligibility
from my_pa.domain.communications.coverage import (
    RangeState,
    WindowFact,
    range_coverage,
    summarize_coverage,
)
from my_pa.domain.communications.export_ledger import (
    Copy,
    ExportLedger,
    copies_of,
    reconcile_exports,
)
from my_pa.domain.communications.model import (
    BodyState,
    CanonicalKey,
    IdentityState,
    Publication,
)

__all__ = ["Export", "ExportComparison", "reconcile_range"]

_PAGE = 500
_WHOLE = frozenset({BodyState.PRESENT.value, BodyState.EMPTY.value})


@dataclass(frozen=True, slots=True)
class Export:
    """One original export the caller has read, by its file digest."""

    file_sha256: str
    publication: Publication
    #: From its verified publication receipt; `None` when there is none.
    readable_by: datetime | None = None


def _stored(
    unit: UnitOfWork, principal_id: str, start: datetime, end: datetime
) -> list[CommunicationMessageRecord]:
    """Every stored message of the range, by the keyset of the search's own browse order."""
    found: list[CommunicationMessageRecord] = []
    after: tuple[int, int, int, datetime, str] | None = None
    while True:
        rows = unit.communications.search_messages(
            principal_id,
            CommunicationSearchQuery(
                query=None,
                english_terms=False,
                text_fallback=False,
                phrases=(),
                excluded=None,
                identifiers=(),
                identifier_version="",
                participants=(),
                participants_all=False,
                from_utc=start,
                to_utc=end,
                folder_role=None,
                conversation_id=None,
                collapse=False,
                after=after,
                limit=_PAGE,
            ),
        )
        found += unit.communications.list_messages(principal_id, [row.message_id for row in rows])
        if len(rows) < _PAGE:
            return found
        last = rows[-1]
        after = (last.tier, last.rank, last.overlap, last.message_time, last.message_id)


def reconcile_range(
    unit: UnitOfWork,
    principal_id: str,
    exports: Sequence[Export],
    *,
    start: datetime,
    end: datetime,
    cutoff: datetime,
) -> ExportLedger:
    """One line for each message of `[start, end]` (whole seconds, inclusive)."""
    sources = communications_source_ids(unit, principal_id)
    clocks = {c.snapshot_id: c for c in unit.ingestion.list_snapshot_clocks(principal_id, sources)}
    # One file can stand in two workspaces, and is a batch of each: all its clocks count.
    held: dict[str, list[SnapshotClocks]] = {}
    for source in sources:
        for snapshot in unit.ingestion.list_snapshots(principal_id, source):
            if (own := clocks.get(snapshot.snapshot_id)) is not None:
                held.setdefault(snapshot.file_sha256, []).append(own)
    copies: list[Copy] = []
    unusable: list[tuple[str, int]] = []
    windows: list[WindowFact] = []
    for export in exports:
        batches = held.get(export.file_sha256, [])
        proofs = [export.readable_by, *(one.proven_at for one in batches)]
        readable_by = min((one for one in proofs if one is not None), default=None)
        found, lost = copies_of(
            export.publication,
            export.file_sha256,
            readable_by=readable_by,
        )
        in_range = {
            item.primary_ordinal
            for item in export.publication.items
            if start <= item.message_time.replace(microsecond=0) <= end
        }
        copies += [one for one in found if one.ordinal in in_range]
        unusable += lost
        if readable_by is not None and readable_by < cutoff:
            window = export.publication.window
            state = export.publication.coverage_overall.value
            windows.append(WindowFact(window.start_utc, window.end_utc, state, ()))
    proven = [s for s, c in clocks.items() if eligibility(c, cutoff) is Eligibility.BEFORE]
    stored = _stored(unit, principal_id, start, end)
    known: set[str] = set()
    for page in range(0, len(stored), _PAGE):
        ids = [message.message_id for message in stored[page : page + _PAGE]]
        known |= unit.communications.list_text_known(principal_id, ids, proven)
    copies += [_native(message, clocks, message.message_id in known) for message in stored]
    windows += coverage_facts(unit, principal_id, sources, only=proven)
    covered = summarize_coverage(windows, now=cutoff)
    whole = range_coverage(covered.intervals, start=start, end=end).state is RangeState.COMPLETE
    return reconcile_exports(copies, cutoff=cutoff, range_covered=whole, unusable=unusable)


class ExportComparison:
    """`reconcile_range` over files of an admitted source's workspace, read-only."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        stores: Callable[[str], FileWorkspaceStore],
        parse: Callable[[bytes], ParsedPublication],
        max_bytes: int,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._stores = stores
        self._parse = parse
        self._max_bytes = max_bytes

    def _export(self, workspace_id: str, path: str) -> Export:
        data = read_whole(self._stores(workspace_id), path, self._max_bytes)
        publication = None if data is None else self._parse(data).publication
        if data is None or publication is None:
            raise EvidenceUnavailableError
        return Export(hashlib.sha256(data).hexdigest(), publication)

    def compare(
        self,
        principal_id: str,
        files: Sequence[tuple[str, str]],
        *,
        start: datetime,
        end: datetime,
        cutoff: datetime,
    ) -> ExportLedger:
        """`files` are `(workspace_id, path)`; a file no batch holds has no proven moment.

        `EvidenceUnavailableError` when one is missing, moved, too large, or no publication.
        """
        exports = [self._export(workspace_id, path) for workspace_id, path in files]
        with self._unit_of_work() as unit:
            return reconcile_range(unit, principal_id, exports, start=start, end=end, cutoff=cutoff)


def _native(
    message: CommunicationMessageRecord, clocks: dict[str, SnapshotClocks], text_known: bool
) -> Copy:
    """The stored message: readable once its own snapshot was, and one that proves its text.

    `text_known`: one readable before the cutoff proves it (`list_text_known`).
    """
    text = message.projection
    needed = [clocks.get(message.first_snapshot_id)]
    if not text_known:
        needed.append(clocks.get(text.text_snapshot_id))
    proven = [None if one is None else one.proven_at for one in needed]
    recorded = [one.recorded_at for one in needed if one is not None and one.recorded_at]
    return Copy(
        key=CanonicalKey(
            message.mailbox_ref, IdentityState(message.identity_kind), message.identity_value
        ),
        conversation_id=message.conversation_id,
        sender=message.sender_address,
        body_sha256=text.body_sha256,
        whole_body=text.body_state in _WHOLE,
        cut=text.body_state == BodyState.TRUNCATED.value,
        file_sha256="",
        ordinal=text.text_record_ordinal,
        readable_by=None if None in proven else max(one for one in proven if one is not None),
        not_before=max(recorded, default=None),
        native=True,
    )
