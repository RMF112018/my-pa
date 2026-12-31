"""FAST doubles for the WP3a ingestion lifecycle and its communications consumer.

* `IngestWorld` holds every row the two WP3a repositories know, plus the list
  of write calls made (`writes`), so a dry run can be proved to write nothing;
* `IngestUnitOfWork` is the general `FakeUnitOfWork` with real `ingestion` and
  `communications` planes over an `IngestWorld`: entering the block snapshots
  the world and leaving it by exception restores it, so a rolled-back snapshot
  leaves no row, as on PostgreSQL;
* the repositories enforce the revision's guards that the lifecycle relies on:
  one snapshot per `(source, sha256)`, finalize once from `pending`, one path row
  per `(snapshot, path)`, one current row per path, supersede once from NULL,
  one finish per run, one link per `(run, snapshot)`, one message per canonical
  key, one item per provider id, one row per `(snapshot, ordinal)`;
* `FakeStore` is a `FileWorkspaceStore` whose read path works over an
  in-memory tree and whose every other method fails the test.

Everything here is synthetic.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import TracebackType
from typing import Any, Final

from my_pa.contracts.ports import (
    CommunicationConversationStatusRecord,
    CommunicationIdentifierRecord,
    CommunicationMailboxItemRecord,
    CommunicationMessageRecord,
    CommunicationMessageStatusRecord,
    CommunicationObservationRecord,
    CommunicationObservationSignalsRecord,
    CommunicationParticipantRecord,
    CommunicationProjection,
    CommunicationQuarantineRecord,
    CommunicationRederiveDueRecord,
    CommunicationSearchQuery,
    CommunicationSearchQueryShape,
    CommunicationSearchRow,
    CommunicationSelfAddresses,
    CommunicationSignalPassRecord,
    CommunicationSnapshotTally,
    CommunicationsRepository,
    CommunicationStatusFactsRecord,
    CommunicationStatusOverrideEventRecord,
    CommunicationStatusSignalRecord,
    CommunicationStatusStateRecord,
    CommunicationStatusSummary,
    CommunicationStatusViewRecord,
    FileWorkspaceEntry,
    FileWorkspacePage,
    FileWorkspaceReader,
    FileWorkspaceStore,
    IngestConsumer,
    IngestCoverageWindowRecord,
    IngestionRepository,
    IngestRunOutcome,
    IngestRunRecord,
    IngestRunSnapshotRecord,
    IngestSnapshotPathRecord,
    IngestSnapshotRecord,
    IngestSnapshotStatus,
    IngestSourceRecord,
    MeetingContextCandidateQuery,
    MeetingContextCandidateRow,
    RepositoryFailureError,
    TitleTermFrequencies,
    UnitOfWork,
)
from my_pa.domain.communications.availability import SnapshotClocks
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from tests.conftest import FakeUnitOfWork, World


class GuardRefusalError(Exception):
    """What a database guard would have refused (a trigger or a unique index)."""


_STATES = frozenset({"absent", "invalid", "present"})
_FLAG_STATES = frozenset({"absent", "invalid", "present", "unrecognized"})
_FLAG_STATUSES = frozenset({"complete", "flagged", "not_flagged"})
_HEX = re.compile(r"[0-9a-f]+")
#: The participant fields the status facts read (`sender` makes the acting address).
_STATUS_FIELDS: Final = ("from", "sender", "to", "cc", "bcc")


def _acting(observation: CommunicationObservationRecord) -> tuple[str, ...]:
    """An observation's own acting addresses (C2): `sender` when non-empty, else `from`."""
    return tuple(observation.participants.get("sender", ())) or tuple(
        observation.participants.get("from", ())
    )


_SETTABLE: Final = frozenset(
    {
        "replied",
        "forwarded_for_action",
        "forwarded_for_reference",
        "forwarded",
        "waiting_on_me",
        "waiting_on_others",
        "no_action_needed",
    }
)
_CSOV: Final = re.compile(r"^csov_[A-Za-z0-9]{8,64}$")


def override_event_violations(event: CommunicationStatusOverrideEventRecord) -> list[str]:
    """The migration C CHECKs an override event row breaks, by constraint name."""
    found: list[str] = []

    def check(name: str, holds: bool) -> None:
        if not holds:
            found.append(name)

    check("event_id_is_an_opaque_identifier", bool(_CSOV.match(event.event_id)))
    check(
        "supersedes_event_id_is_an_opaque_identifier",
        event.supersedes_event_id is None or bool(_CSOV.match(event.supersedes_event_id)),
    )
    check("an_override_target_kind_is_known", event.target_kind in {"message", "conversation"})
    check(
        "an_override_names_exactly_its_one_target",
        (event.target_kind == "message")
        == (event.message_id is not None and event.conversation_id is None)
        and (event.target_kind == "conversation")
        == (event.conversation_id is not None and event.message_id is None),
    )
    check("an_override_action_is_known", event.action in {"set", "clear"})
    check("an_override_status_is_settable", event.status is None or event.status in _SETTABLE)
    check(
        "an_override_status_is_present_exactly_when_set",
        (event.action == "set") == (event.status is not None),
    )
    check(
        "an_override_clear_supersedes_an_event",
        event.action == "set" or event.supersedes_event_id is not None,
    )
    check("an_override_reason_is_bounded", 1 <= len(event.reason) <= 500)
    check("an_override_idempotency_key_is_bounded", 1 <= len(event.idempotency_key) <= 128)
    check(
        "an_override_request_digest_is_sha256",
        bool(re.fullmatch(r"[0-9a-f]{64}", event.request_sha256)),
    )
    check("an_override_never_supersedes_itself", event.supersedes_event_id != event.event_id)
    return found


def signal_row_violations(row: CommunicationObservationSignalsRecord) -> list[str]:
    """Every CHECK of `communication_observation_signals` (revision `dfbe616e7ccd`) the
    row breaks, by constraint name, in declaration order. Parity-tested against the
    revision (`tests/database/test_communications_signals.py`)."""
    broken: list[str] = []

    def check(name: str, holds: bool) -> None:
        if not holds:
            broken.append(name)

    check("a_communication_signal_version_is_known", row.signals_version == "comms_signals_v1")
    check("a_communication_signal_verb_state_is_known", row.last_verb_state in _STATES)
    check("a_communication_signal_verb_time_state_is_known", row.last_verb_time_state in _STATES)
    check("a_communication_signal_modified_state_is_known", row.item_modified_state in _STATES)
    check(
        "a_communication_signal_flag_status_is_known",
        row.flag_status is None or row.flag_status in _FLAG_STATUSES,
    )
    check("a_communication_signal_flag_state_is_known", row.flag_state in _FLAG_STATES)
    check(
        "a_communication_signal_verb_matches_its_state",
        (row.last_verb_state == "present") == (row.last_verb is not None),
    )
    check(
        "a_communication_signal_verb_time_matches_its_state",
        (row.last_verb_time_state == "present") == (row.last_verb_utc is not None),
    )
    check(
        "a_communication_signal_modified_time_matches_its_state",
        (row.item_modified_state == "present") == (row.item_modified_utc is not None),
    )
    check(
        "a_communication_signal_flag_matches_its_state",
        (row.flag_state == "present") == (row.flag_status is not None),
    )
    index = row.conversation_index_hex
    check(
        "a_communication_signal_conversation_index_is_hex_blocks",
        index is None
        or (
            _HEX.fullmatch(index) is not None
            and 44 <= len(index) <= 4096
            and (len(index) - 44) % 10 == 0
        ),
    )
    check(
        "a_communication_signal_in_reply_to_is_bounded",
        row.in_reply_to is None or 1 <= len(row.in_reply_to) <= 998,
    )
    # `reference_ids` is NULL when there is no token, so an empty tuple is NULL.
    check("a_communication_signal_references_are_bounded", len(row.references) <= 100)
    return broken


@dataclass
class IngestWorld:
    sources: dict[tuple[str, str], IngestSourceRecord] = field(default_factory=dict)
    snapshots: dict[tuple[str, str], IngestSnapshotRecord] = field(default_factory=dict)
    paths: dict[tuple[str, str, str], IngestSnapshotPathRecord] = field(default_factory=dict)
    runs: dict[tuple[str, str], IngestRunRecord] = field(default_factory=dict)
    run_snapshots: dict[tuple[str, str, str], IngestRunSnapshotRecord] = field(default_factory=dict)
    coverage: dict[tuple[str, str], IngestCoverageWindowRecord] = field(default_factory=dict)
    messages: dict[tuple[str, str], CommunicationMessageRecord] = field(default_factory=dict)
    items: dict[tuple[str, str], CommunicationMailboxItemRecord] = field(default_factory=dict)
    observations: dict[tuple[str, str], CommunicationObservationRecord] = field(
        default_factory=dict
    )
    participants: dict[tuple[str, str, str, str], CommunicationParticipantRecord] = field(
        default_factory=dict
    )
    identifiers: dict[tuple[str, str, str, str, str], CommunicationIdentifierRecord] = field(
        default_factory=dict
    )
    quarantine: dict[tuple[str, str], CommunicationQuarantineRecord] = field(default_factory=dict)
    #: WP-MS1: signal rows by `(principal, observation_id)`, passes by
    #: `(principal, snapshot_id, signals_version)`.
    signals: dict[tuple[str, str], CommunicationObservationSignalsRecord] = field(
        default_factory=dict
    )
    signal_passes: dict[tuple[str, str, str], CommunicationSignalPassRecord] = field(
        default_factory=dict
    )
    #: WP-MS2: status rows by `(principal, message_id)`, conversation rows by
    #: `(principal, conversation_id)`, the state row by `(principal,)`.
    statuses: dict[tuple[str, str], CommunicationMessageStatusRecord] = field(default_factory=dict)
    conversation_statuses: dict[tuple[str, str], CommunicationConversationStatusRecord] = field(
        default_factory=dict
    )
    status_state: dict[tuple[str], CommunicationStatusStateRecord] = field(default_factory=dict)
    #: WP-MS3: override events by `(principal, event_id)`, in append order.
    overrides: dict[tuple[str, str], CommunicationStatusOverrideEventRecord] = field(
        default_factory=dict
    )
    #: WP-MS3 C1 (ruling I-2): each `lock_status_writers` call as
    #: `(principal, timeout_ms)`, and whether a bounded acquisition times out.
    status_locks: list[tuple[str, int | None]] = field(default_factory=list)
    status_lock_busy: bool = False
    #: Whether the open unit of work holds the lock (released at its end), and
    #: whether a tip read or a status write without it fails (the order rule).
    status_lock_held: bool = False
    enforce_status_lock: bool = True
    writes: list[str] = field(default_factory=list)
    commits: int = 0
    rollbacks: int = 0
    #: A write method name that raises on its next call (an injected failure).
    fail_on: set[str] = field(default_factory=set)
    #: The WP4 search's SQL answers, canned (the statement is the database tier's).
    query_shape: CommunicationSearchQueryShape = field(
        default_factory=lambda: CommunicationSearchQueryShape(english_nodes=1, simple_nodes=1)
    )
    search_rows: list[CommunicationSearchRow] = field(default_factory=list)
    search_queries: list[str] = field(default_factory=list)
    search_calls: list[CommunicationSearchQuery] = field(default_factory=list)
    #: The WP5 context statement's answers, canned per Meeting ordinal, and its calls.
    context_rows: list[MeetingContextCandidateRow] = field(default_factory=list)
    #: WP-RANK: canned title-term frequencies; `None` models them from `messages`.
    title_frequencies: TitleTermFrequencies | None = None
    title_frequency_calls: list[tuple[str, ...]] = field(default_factory=list)
    context_calls: list[MeetingContextCandidateQuery] = field(default_factory=list)

    def write(self, name: str) -> None:
        self.writes.append(name)
        if name in self.fail_on:
            self.fail_on.discard(name)
            raise RuntimeError("injected failure")

    def row_count(self) -> int:
        return sum(
            len(table)
            for table in (
                self.sources,
                self.snapshots,
                self.paths,
                self.runs,
                self.run_snapshots,
                self.coverage,
                self.messages,
                self.items,
                self.observations,
                self.participants,
                self.identifiers,
                self.quarantine,
                self.signals,
                self.signal_passes,
                self.statuses,
                self.conversation_statuses,
                self.status_state,
                self.overrides,
            )
        )

    def mine(self, principal_id: str, table: Mapping[Any, Any]) -> list[Any]:
        return [value for key, value in table.items() if key[0] == principal_id]


_ROWS = (
    "sources",
    "snapshots",
    "paths",
    "runs",
    "run_snapshots",
    "coverage",
    "messages",
    "items",
    "observations",
    "participants",
    "identifiers",
    "quarantine",
    "signals",
    "signal_passes",
    "statuses",
    "conversation_statuses",
    "status_state",
    "overrides",
)


class FakeIngestion(IngestionRepository):
    def __init__(self, world: IngestWorld) -> None:
        self.w = world

    def insert_source(self, principal_id: str, source: IngestSourceRecord) -> None:
        self.w.write("insert_source")
        self.w.sources[(principal_id, source.ingest_source_id)] = source

    def get_source(self, principal_id: str, ingest_source_id: str) -> IngestSourceRecord | None:
        return self.w.sources.get((principal_id, ingest_source_id))

    def list_sources(
        self, principal_id: str, *, enabled_only: bool = False
    ) -> tuple[IngestSourceRecord, ...]:
        rows = [
            s for s in self.w.mine(principal_id, self.w.sources) if s.enabled or not enabled_only
        ]
        return tuple(sorted(rows, key=lambda s: s.ingest_source_id))

    def set_source_enabled(self, principal_id: str, ingest_source_id: str, enabled: bool) -> None:
        self.w.write("set_source_enabled")
        key = (principal_id, ingest_source_id)
        if key not in self.w.sources:
            raise RepositoryFailureError
        self.w.sources[key] = replace(self.w.sources[key], enabled=enabled)

    def find_snapshot(
        self, principal_id: str, ingest_source_id: str, file_sha256: str
    ) -> IngestSnapshotRecord | None:
        return next(
            (
                s
                for s in self.w.mine(principal_id, self.w.snapshots)
                if s.ingest_source_id == ingest_source_id and s.file_sha256 == file_sha256
            ),
            None,
        )

    def get_snapshot(self, principal_id: str, snapshot_id: str) -> IngestSnapshotRecord | None:
        return self.w.snapshots.get((principal_id, snapshot_id))

    def list_snapshots(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[IngestSnapshotRecord, ...]:
        rows = [
            s
            for s in self.w.mine(principal_id, self.w.snapshots)
            if s.ingest_source_id == ingest_source_id
        ]
        return tuple(sorted(rows, key=lambda s: (s.first_seen_at, s.snapshot_id)))

    def insert_snapshot(self, principal_id: str, snapshot: IngestSnapshotRecord) -> None:
        self.w.write("insert_snapshot")
        if self.find_snapshot(principal_id, snapshot.ingest_source_id, snapshot.file_sha256):
            raise GuardRefusalError("one_ingest_snapshot_per_source_content")
        self.w.snapshots[(principal_id, snapshot.snapshot_id)] = snapshot

    def finalize_snapshot(
        self,
        principal_id: str,
        snapshot_id: str,
        *,
        status: IngestSnapshotStatus,
        rejection_code: str | None,
        parser_version: str | None,
    ) -> None:
        self.w.write("finalize_snapshot")
        key = (principal_id, snapshot_id)
        if key not in self.w.snapshots:
            raise RepositoryFailureError
        current = self.w.snapshots[key]
        if current.status is not IngestSnapshotStatus.PENDING or status is (
            IngestSnapshotStatus.PENDING
        ):
            raise GuardRefusalError("a snapshot is finalized once")
        if (status is IngestSnapshotStatus.REJECTED) != (rejection_code is not None):
            raise GuardRefusalError("a_rejected_ingest_snapshot_names_its_code")
        self.w.snapshots[key] = replace(
            current, status=status, rejection_code=rejection_code, parser_version=parser_version
        )

    def insert_snapshot_path(self, principal_id: str, path: IngestSnapshotPathRecord) -> None:
        self.w.write("insert_snapshot_path")
        key = (principal_id, path.snapshot_id, path.relative_path)
        if key in self.w.paths:
            raise GuardRefusalError("ingest_snapshot_paths_pkey")
        if (principal_id, path.snapshot_id) not in self.w.snapshots:
            raise GuardRefusalError("a path names a snapshot")
        if path.superseded_by_snapshot_id is None and self.current_path(
            principal_id, path.ingest_source_id, path.relative_path
        ):
            raise GuardRefusalError("one_current_ingest_snapshot_per_path")
        self.w.paths[key] = path

    def current_path(
        self, principal_id: str, ingest_source_id: str, relative_path: str
    ) -> IngestSnapshotPathRecord | None:
        return next(
            (
                p
                for p in self.w.mine(principal_id, self.w.paths)
                if p.ingest_source_id == ingest_source_id
                and p.relative_path == relative_path
                and p.superseded_by_snapshot_id is None
            ),
            None,
        )

    def supersede_path(
        self,
        principal_id: str,
        snapshot_id: str,
        relative_path: str,
        *,
        superseded_by_snapshot_id: str,
        superseded_at: datetime,
    ) -> None:
        self.w.write("supersede_path")
        key = (principal_id, snapshot_id, relative_path)
        if key not in self.w.paths:
            raise RepositoryFailureError
        current = self.w.paths[key]
        if current.superseded_by_snapshot_id is not None:
            raise GuardRefusalError("a path is superseded once, from NULL")
        self.w.paths[key] = replace(
            current,
            superseded_by_snapshot_id=superseded_by_snapshot_id,
            superseded_at=superseded_at,
        )

    def list_snapshot_paths(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[IngestSnapshotPathRecord, ...]:
        rows = [
            p
            for p in self.w.mine(principal_id, self.w.paths)
            if p.ingest_source_id == ingest_source_id
        ]
        return tuple(sorted(rows, key=lambda p: (p.relative_path, p.first_seen_at, p.snapshot_id)))

    def list_paths_of_snapshot(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[IngestSnapshotPathRecord, ...]:
        rows = [p for p in self.w.mine(principal_id, self.w.paths) if p.snapshot_id == snapshot_id]
        return tuple(sorted(rows, key=lambda p: (p.first_seen_at, p.relative_path)))

    def find_snapshot_path(
        self, principal_id: str, snapshot_id: str, relative_path: str
    ) -> IngestSnapshotPathRecord | None:
        return self.w.paths.get((principal_id, snapshot_id, relative_path))

    def insert_run(self, principal_id: str, run: IngestRunRecord) -> None:
        self.w.write("insert_run")
        self.w.runs[(principal_id, run.run_id)] = run

    def get_run(self, principal_id: str, run_id: str) -> IngestRunRecord | None:
        return self.w.runs.get((principal_id, run_id))

    def latest_finished_run(
        self, principal_id: str, ingest_source_id: str
    ) -> IngestRunRecord | None:
        ended = [
            run
            for run in self.w.mine(principal_id, self.w.runs)
            if run.ingest_source_id == ingest_source_id and run.finished_at is not None
        ]
        return max(ended, key=lambda run: (run.started_at, run.run_id), default=None)

    def count_refused(self, principal_id: str, ingest_source_id: str, since: datetime) -> int:
        raise NotImplementedError

    def finish_run(
        self,
        principal_id: str,
        run_id: str,
        *,
        finished_at: datetime,
        outcome: IngestRunOutcome,
        counts: Mapping[str, int],
    ) -> None:
        self.w.write("finish_run")
        key = (principal_id, run_id)
        if key not in self.w.runs:
            raise RepositoryFailureError
        if self.w.runs[key].finished_at is not None:
            raise GuardRefusalError("a run finishes once")
        self.w.runs[key] = replace(
            self.w.runs[key], finished_at=finished_at, outcome=outcome, counts=dict(counts)
        )

    def link_run_snapshot(self, principal_id: str, link: IngestRunSnapshotRecord) -> None:
        self.w.write("link_run_snapshot")
        key = (principal_id, link.run_id, link.snapshot_id)
        if key in self.w.run_snapshots:
            raise GuardRefusalError("ingest_run_snapshots_pkey")
        self.w.run_snapshots[key] = link

    def list_run_snapshots(
        self, principal_id: str, run_id: str
    ) -> tuple[IngestRunSnapshotRecord, ...]:
        rows = [
            link
            for link in self.w.mine(principal_id, self.w.run_snapshots)
            if link.run_id == run_id
        ]
        return tuple(sorted(rows, key=lambda link: (link.recorded_at, link.snapshot_id)))

    def list_snapshot_clocks(
        self, principal_id: str, ingest_source_ids: Sequence[str]
    ) -> tuple[SnapshotClocks, ...]:
        raise NotImplementedError("proved on PostgreSQL only")

    def insert_coverage_window(self, principal_id: str, window: IngestCoverageWindowRecord) -> None:
        self.w.write("insert_coverage_window")
        key = (principal_id, window.snapshot_id)
        if key in self.w.coverage:
            raise GuardRefusalError("one_ingest_coverage_window_per_snapshot")
        self.w.coverage[key] = window

    def list_coverage_windows(
        self, principal_id: str, ingest_source_id: str
    ) -> tuple[IngestCoverageWindowRecord, ...]:
        rows = [
            c
            for c in self.w.mine(principal_id, self.w.coverage)
            if c.ingest_source_id == ingest_source_id
        ]
        return tuple(sorted(rows, key=lambda c: (c.start_utc, c.end_utc, c.coverage_window_id)))

    def get_coverage_window(
        self, principal_id: str, snapshot_id: str
    ) -> IngestCoverageWindowRecord | None:
        return self.w.coverage.get((principal_id, snapshot_id))


class FakeCommunications(CommunicationsRepository):
    def __init__(self, world: IngestWorld) -> None:
        self.w = world

    def get_message(
        self, principal_id: str, message_id: str, *, for_update: bool = False
    ) -> CommunicationMessageRecord | None:
        return self.w.messages.get((principal_id, message_id))

    def find_message_by_identity(
        self,
        principal_id: str,
        mailbox_ref: str,
        identity_kind: str,
        identity_value: str,
        *,
        for_update: bool = False,
    ) -> CommunicationMessageRecord | None:
        return next(
            (
                m
                for m in self.w.mine(principal_id, self.w.messages)
                if (m.mailbox_ref, m.identity_kind, m.identity_value)
                == (mailbox_ref, identity_kind, identity_value)
            ),
            None,
        )

    def find_item_by_provider_id(
        self, principal_id: str, mailbox_ref: str, provider_id: str
    ) -> CommunicationMailboxItemRecord | None:
        return next(
            (
                i
                for i in self.w.mine(principal_id, self.w.items)
                if (i.mailbox_ref, i.provider_id) == (mailbox_ref, provider_id)
            ),
            None,
        )

    def find_message_by_provider_id(
        self,
        principal_id: str,
        mailbox_ref: str,
        provider_id: str,
        *,
        for_update: bool = False,
    ) -> CommunicationMessageRecord | None:
        item = self.find_item_by_provider_id(principal_id, mailbox_ref, provider_id)
        return None if item is None else self.get_message(principal_id, item.message_id)

    def list_items(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationMailboxItemRecord, ...]:
        rows = [i for i in self.w.mine(principal_id, self.w.items) if i.message_id == message_id]
        return tuple(sorted(rows, key=lambda i: i.item_id))

    def insert_message(self, principal_id: str, message: CommunicationMessageRecord) -> None:
        self.w.write("insert_message")
        if self.find_message_by_identity(
            principal_id, message.mailbox_ref, message.identity_kind, message.identity_value
        ):
            raise GuardRefusalError("one_communication_message_per_identity")
        projection = message.projection
        if projection.search_text is not None and projection.body_state in {
            "withheld",
            "truncated",
        }:
            raise GuardRefusalError("a_withheld_or_truncated_body_has_no_search_text")
        self.w.messages[(principal_id, message.message_id)] = message

    def _change(self, principal_id: str, message_id: str, **changes: object) -> None:
        key = (principal_id, message_id)
        if key not in self.w.messages:
            raise RepositoryFailureError
        self.w.messages[key] = replace(self.w.messages[key], **changes)  # type: ignore[arg-type]

    def update_message_projection(
        self,
        principal_id: str,
        message_id: str,
        *,
        projection: CommunicationProjection,
        latest_snapshot_id: str,
    ) -> None:
        self.w.write("update_message_projection")
        self._change(
            principal_id, message_id, projection=projection, latest_snapshot_id=latest_snapshot_id
        )

    def set_latest_snapshot(self, principal_id: str, message_id: str, snapshot_id: str) -> None:
        self.w.write("set_latest_snapshot")
        self._change(principal_id, message_id, latest_snapshot_id=snapshot_id)

    def set_message_flags(
        self,
        principal_id: str,
        message_id: str,
        *,
        identity_conflict: bool | None = None,
        participants_reconciled: bool | None = None,
        participants_disagreed: bool | None = None,
    ) -> None:
        self.w.write("set_message_flags")
        changes = {
            name: value
            for name, value in (
                ("identity_conflict", identity_conflict),
                ("participants_reconciled", participants_reconciled),
                ("participants_disagreed", participants_disagreed),
            )
            if value is not None
        }
        if not changes:
            raise ValueError("set_message_flags names no flag")
        self._change(principal_id, message_id, **changes)

    def set_source_unavailable(
        self, principal_id: str, message_id: str, *, source_unavailable: bool
    ) -> None:
        self.w.write("set_source_unavailable")
        self._change(principal_id, message_id, source_unavailable=source_unavailable)

    def set_identifiers_version(self, principal_id: str, message_id: str, version: str) -> None:
        self.w.write("set_identifiers_version")
        self._change(principal_id, message_id, identifiers_version=version)

    def insert_item(self, principal_id: str, item: CommunicationMailboxItemRecord) -> None:
        self.w.write("insert_item")
        if self.find_item_by_provider_id(principal_id, item.mailbox_ref, item.provider_id):
            raise GuardRefusalError("one_mailbox_item_per_provider_id")
        if (principal_id, item.message_id) not in self.w.messages:
            raise GuardRefusalError("an item names a message")
        self.w.items[(principal_id, item.item_id)] = item

    def _ordinal_taken(self, principal_id: str, snapshot_id: str, ordinal: int) -> bool:
        return any(
            (row.snapshot_id, row.record_ordinal) == (snapshot_id, ordinal)
            for table in (self.w.observations, self.w.quarantine)
            for row in self.w.mine(principal_id, table)
        )

    def insert_observation(
        self, principal_id: str, observation: CommunicationObservationRecord
    ) -> None:
        self.w.write("insert_observation")
        if self._ordinal_taken(principal_id, observation.snapshot_id, observation.record_ordinal):
            raise GuardRefusalError("one row per record ordinal")
        if (principal_id, observation.item_id) not in self.w.items:
            raise GuardRefusalError("an observation names an item")
        self.w.observations[(principal_id, observation.observation_id)] = observation

    def insert_participants(
        self, principal_id: str, participants: Sequence[CommunicationParticipantRecord]
    ) -> int:
        self.w.write("insert_participants")
        added = 0
        for participant in participants:
            key = (principal_id, participant.message_id, participant.field, participant.address)
            if key not in self.w.participants:
                self.w.participants[key] = participant
                added += 1
        return added

    def list_participants(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationParticipantRecord, ...]:
        rows = [
            p for p in self.w.mine(principal_id, self.w.participants) if p.message_id == message_id
        ]
        return tuple(sorted(rows, key=lambda p: (p.field, p.address)))

    def insert_identifiers(
        self, principal_id: str, identifiers: Sequence[CommunicationIdentifierRecord]
    ) -> int:
        self.w.write("insert_identifiers")
        added = 0
        for identifier in identifiers:
            key = (
                principal_id,
                identifier.message_id,
                identifier.kind,
                identifier.value,
                identifier.extractor_version,
            )
            if key not in self.w.identifiers:
                self.w.identifiers[key] = identifier
                added += 1
        return added

    def list_identifiers(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationIdentifierRecord, ...]:
        rows = [
            i for i in self.w.mine(principal_id, self.w.identifiers) if i.message_id == message_id
        ]
        return tuple(sorted(rows, key=lambda i: (i.extractor_version, i.kind, i.value)))

    def insert_quarantine(
        self, principal_id: str, quarantine: CommunicationQuarantineRecord
    ) -> None:
        self.w.write("insert_quarantine")
        if self._ordinal_taken(principal_id, quarantine.snapshot_id, quarantine.record_ordinal):
            raise GuardRefusalError("one row per record ordinal")
        self.w.quarantine[(principal_id, quarantine.quarantine_id)] = quarantine

    def list_observations(
        self, principal_id: str, message_id: str
    ) -> tuple[CommunicationObservationRecord, ...]:
        items = {i.item_id for i in self.list_items(principal_id, message_id)}
        rows = [o for o in self.w.mine(principal_id, self.w.observations) if o.item_id in items]
        return tuple(sorted(rows, key=lambda o: (o.snapshot_id, o.record_ordinal)))

    def tally_snapshot(self, principal_id: str, snapshot_id: str) -> CommunicationSnapshotTally:
        return CommunicationSnapshotTally(
            observations=sum(
                1
                for o in self.w.mine(principal_id, self.w.observations)
                if o.snapshot_id == snapshot_id
            ),
            quarantined=sum(
                1
                for q in self.w.mine(principal_id, self.w.quarantine)
                if q.snapshot_id == snapshot_id
            ),
        )

    def _rederive_due(
        self,
        principal_id: str,
        search_text_version: str,
        identifiers_version: str,
        ingest_source_id: str | None,
    ) -> list[CommunicationMessageRecord]:
        def in_scope(message: CommunicationMessageRecord) -> bool:
            if ingest_source_id is None:
                return True
            snapshot = self.w.snapshots.get((principal_id, message.projection.text_snapshot_id))
            return snapshot is not None and snapshot.ingest_source_id == ingest_source_id

        due = [
            m
            for m in self.w.mine(principal_id, self.w.messages)
            if (
                m.projection.search_text_version != search_text_version
                or m.identifiers_version != identifiers_version
                or m.source_unavailable
            )
            and in_scope(m)
        ]
        return sorted(due, key=lambda m: m.message_id)

    def list_rederive_due(
        self,
        principal_id: str,
        *,
        search_text_version: str,
        identifiers_version: str,
        ingest_source_id: str | None = None,
        limit: int,
    ) -> tuple[CommunicationRederiveDueRecord, ...]:
        due = self._rederive_due(
            principal_id, search_text_version, identifiers_version, ingest_source_id
        )
        return tuple(
            CommunicationRederiveDueRecord(
                message_id=m.message_id,
                search_text_version=m.projection.search_text_version,
                identifiers_version=m.identifiers_version,
                source_unavailable=m.source_unavailable,
                text_snapshot_id=m.projection.text_snapshot_id,
            )
            for m in due[:limit]
        )

    def count_rederive_due(
        self,
        principal_id: str,
        *,
        search_text_version: str,
        identifiers_version: str,
        ingest_source_id: str | None = None,
    ) -> int:
        return len(
            self._rederive_due(
                principal_id, search_text_version, identifiers_version, ingest_source_id
            )
        )

    # --- the WP-MS1 signals: the revision's guards, modelled --------------------------

    def insert_observation_signals(
        self, principal_id: str, rows: Sequence[CommunicationObservationSignalsRecord]
    ) -> int:
        self.w.write("insert_observation_signals")
        for row in rows:
            key = (principal_id, row.observation_id)
            if key in self.w.signals:
                raise GuardRefusalError("communication_observation_signals_pkey")
            if key not in self.w.observations:
                raise GuardRefusalError("a signal row names an observation of its principal")
            refused = signal_row_violations(row)
            if refused:
                raise GuardRefusalError(refused[0])
            self.w.signals[key] = row
        return len(rows)

    def insert_signal_pass(
        self, principal_id: str, signal_pass: CommunicationSignalPassRecord
    ) -> None:
        self.w.write("insert_signal_pass")
        key = (principal_id, signal_pass.snapshot_id, signal_pass.signals_version)
        if key in self.w.signal_passes:
            raise GuardRefusalError("communication_signal_passes_pkey")
        if (principal_id, signal_pass.snapshot_id) not in self.w.snapshots:
            raise GuardRefusalError("a signal pass names a snapshot of its principal")
        self.w.signal_passes[key] = signal_pass

    def has_signal_pass(self, principal_id: str, snapshot_id: str, signals_version: str) -> bool:
        return (principal_id, snapshot_id, signals_version) in self.w.signal_passes

    def _signal_pass_due(
        self, principal_id: str, signals_version: str, ingest_source_id: str | None
    ) -> list[str]:
        sources = {
            source.ingest_source_id
            for source in self.w.mine(principal_id, self.w.sources)
            if source.consumer is IngestConsumer.COMMUNICATIONS_EVIDENCE_V2
        }
        return sorted(
            snapshot.snapshot_id
            for snapshot in self.w.mine(principal_id, self.w.snapshots)
            if snapshot.status is IngestSnapshotStatus.INGESTED
            and snapshot.ingest_source_id in sources
            and (ingest_source_id is None or snapshot.ingest_source_id == ingest_source_id)
            and not self.has_signal_pass(principal_id, snapshot.snapshot_id, signals_version)
        )

    def list_signal_pass_due(
        self,
        principal_id: str,
        *,
        signals_version: str,
        ingest_source_id: str | None = None,
        limit: int,
    ) -> tuple[str, ...]:
        return tuple(self._signal_pass_due(principal_id, signals_version, ingest_source_id)[:limit])

    def count_signal_pass_due(
        self, principal_id: str, *, signals_version: str, ingest_source_id: str | None = None
    ) -> int:
        return len(self._signal_pass_due(principal_id, signals_version, ingest_source_id))

    def list_snapshot_observations(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[CommunicationObservationRecord, ...]:
        rows = [
            o
            for o in self.w.mine(principal_id, self.w.observations)
            if o.snapshot_id == snapshot_id
        ]
        return tuple(sorted(rows, key=lambda o: o.record_ordinal))

    def list_observation_signals(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[CommunicationObservationSignalsRecord, ...]:
        observations = {
            o.observation_id
            for o in self.w.mine(principal_id, self.w.observations)
            if o.snapshot_id == snapshot_id
        }
        rows = [
            r for r in self.w.mine(principal_id, self.w.signals) if r.observation_id in observations
        ]
        return tuple(sorted(rows, key=lambda r: r.observation_id))

    def list_snapshot_message_keys(
        self, principal_id: str, snapshot_id: str
    ) -> tuple[tuple[str, str | None], ...]:
        items = {i.item_id: i.message_id for i in self.w.mine(principal_id, self.w.items)}
        ids = {
            items[o.item_id]
            for o in self.w.mine(principal_id, self.w.observations)
            if o.snapshot_id == snapshot_id
        }
        return tuple((m, self.w.messages[(principal_id, m)].conversation_id) for m in sorted(ids))

    # --- the WP-MS2 status projection (the SQL's fake parity, D0 section 3) ---------------

    def list_status_facts(
        self,
        principal_id: str,
        *,
        conversation_ids: Sequence[str] = (),
        message_ids: Sequence[str] = (),
    ) -> tuple[CommunicationStatusFactsRecord, ...]:
        items = {i.item_id: i for i in self.w.mine(principal_id, self.w.items)}
        rows = []
        for m in sorted(self.w.mine(principal_id, self.w.messages), key=lambda m: m.message_id):
            if not (
                (m.conversation_id is not None and m.conversation_id in conversation_ids)
                or m.message_id in message_ids
            ):
                continue
            fields: dict[str, list[str]] = {}
            for p in sorted(
                self.w.mine(principal_id, self.w.participants), key=lambda p: (p.field, p.address)
            ):
                if p.message_id == m.message_id and p.field in _STATUS_FIELDS:
                    fields.setdefault(p.field, []).append(p.address)
            sent = [
                o
                for o in self.w.mine(principal_id, self.w.observations)
                if o.folder_role == "sent" and items[o.item_id].message_id == m.message_id
            ]
            projection = m.projection
            rows.append(
                CommunicationStatusFactsRecord(
                    message_id=m.message_id,
                    conversation_id=m.conversation_id,
                    message_time=m.message_time,
                    identity_kind=m.identity_kind,
                    identity_value=m.identity_value,
                    subject=m.subject,
                    sender_address=m.sender_address,
                    search_text=projection.search_text,
                    search_text_basis=projection.search_text_basis,
                    search_text_flags=tuple(sorted(projection.search_text_flags)),
                    text_snapshot_id=projection.text_snapshot_id,
                    text_record_ordinal=projection.text_record_ordinal,
                    participants={f: tuple(a) for f, a in sorted(fields.items())},
                    sent_lane=bool(sent),
                    sent_acting=tuple(sorted({a for o in sent for a in _acting(o)})),
                )
            )
        return tuple(rows)

    def list_status_signals(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationStatusSignalRecord, ...]:
        items = {i.item_id: i for i in self.w.mine(principal_id, self.w.items)}
        rows = []
        for signal in self.w.mine(principal_id, self.w.signals):
            observation = self.w.observations[(principal_id, signal.observation_id)]
            item = items[observation.item_id]
            if item.message_id not in message_ids:
                continue
            window = self.w.coverage.get((principal_id, observation.snapshot_id))
            snapshot = self.w.snapshots[(principal_id, observation.snapshot_id)]
            rows.append(
                CommunicationStatusSignalRecord(
                    message_id=item.message_id,
                    item_id=item.item_id,
                    snapshot_id=observation.snapshot_id,
                    record_ordinal=observation.record_ordinal,
                    window_start=None if window is None else window.start_utc,
                    window_end=None if window is None else window.end_utc,
                    file_sha256=snapshot.file_sha256,
                    signals=signal,
                )
            )
        return tuple(sorted(rows, key=lambda r: (r.message_id, r.signals.observation_id)))

    @staticmethod
    def _spellings(tokens: Sequence[str]) -> set[str]:
        return {spelling for token in tokens for spelling in (token, f"<{token}>")}

    def list_messages_linking_to(self, principal_id: str, tokens: Sequence[str]) -> tuple[str, ...]:
        spellings = self._spellings(tokens)
        items = {i.item_id: i.message_id for i in self.w.mine(principal_id, self.w.items)}
        found = set()
        for signal in self.w.mine(principal_id, self.w.signals):
            if signal.in_reply_to in spellings or spellings & set(signal.references):
                observation = self.w.observations[(principal_id, signal.observation_id)]
                found.add(items[observation.item_id])
        return tuple(sorted(found))

    def list_message_keys_by_message_id(
        self, principal_id: str, tokens: Sequence[str]
    ) -> tuple[tuple[str, str | None], ...]:
        spellings = self._spellings(tokens)
        return tuple(
            sorted(
                (m.message_id, m.conversation_id)
                for m in self.w.mine(principal_id, self.w.messages)
                if m.identity_kind == "provider_returned" and m.identity_value in spellings
            )
        )

    def list_message_statuses(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationMessageStatusRecord, ...]:
        return tuple(
            r for r in self.w.mine(principal_id, self.w.statuses) if r.message_id in message_ids
        )

    def list_conversation_statuses(
        self, principal_id: str, conversation_ids: Sequence[str]
    ) -> tuple[CommunicationConversationStatusRecord, ...]:
        return tuple(
            r
            for r in self.w.mine(principal_id, self.w.conversation_statuses)
            if r.conversation_id in conversation_ids
        )

    def upsert_message_statuses(
        self, principal_id: str, rows: Sequence[CommunicationMessageStatusRecord]
    ) -> int:
        if not rows:
            return 0
        self._locked("upsert_message_statuses")
        self.w.write("upsert_message_statuses")
        for row in rows:
            message = self.w.messages.get((principal_id, row.message_id))
            if message is None:
                raise GuardRefusalError("a_message_status_names_a_message_of_its_principal")
            held = self.w.statuses.get((principal_id, row.message_id))
            if held is not None and held.conversation_id != row.conversation_id:
                raise GuardRefusalError("communication_status_messages changes only its projection")
            if row.automation_sensitive and row.status != "waiting_on_me":
                raise GuardRefusalError("only_a_waiting_message_status_is_automation_sensitive")
            if not 1 <= len(row.evidence_message_ids) <= 10 or len(row.reasons) > 12:
                raise GuardRefusalError("a_message_status_has_bounded_evidence")
            self._override_columns(principal_id, "message", row)
            self.w.statuses[(principal_id, row.message_id)] = row
        return len(rows)

    def upsert_conversation_statuses(
        self, principal_id: str, rows: Sequence[CommunicationConversationStatusRecord]
    ) -> int:
        if not rows:
            return 0
        self._locked("upsert_conversation_statuses")
        self.w.write("upsert_conversation_statuses")
        for row in rows:
            if (principal_id, row.latest_message_id) not in self.w.messages:
                raise GuardRefusalError(
                    "a_conversation_status_names_a_latest_message_of_its_principal"
                )
            self._override_columns(principal_id, "conversation", row)
            self.w.conversation_statuses[(principal_id, row.conversation_id)] = row
        return len(rows)

    def _override_columns(
        self,
        principal_id: str,
        prefix: str,
        row: CommunicationMessageStatusRecord | CommunicationConversationStatusRecord,
    ) -> None:
        """Migration C's CHECKs and foreign key on the override projection columns."""
        event = row.active_override_event_id
        if (event is None) != (row.active_override_recorded_at is None):
            raise GuardRefusalError(f"a_{prefix}_status_override_time_has_its_event")
        if (event is not None and row.basis != "override") or (
            prefix == "message" and event is None and row.basis == "override"
        ):
            raise GuardRefusalError(f"a_{prefix}_status_override_basis_has_its_event")
        if event is None and row.newer_activity_since_override:
            raise GuardRefusalError(f"a_{prefix}_status_newer_activity_has_its_override")
        if event is not None and (principal_id, event) not in self.w.overrides:
            raise GuardRefusalError(f"a_{prefix}_status_override_names_an_event_of_its_principal")

    def get_status_state(self, principal_id: str) -> CommunicationStatusStateRecord | None:
        return self.w.status_state.get((principal_id,))

    def put_status_state(self, principal_id: str, state: CommunicationStatusStateRecord) -> None:
        self._locked("put_status_state")
        self.w.write("put_status_state")
        self.w.status_state[(principal_id,)] = state

    def _due_keys(
        self, principal_id: str, rule_version: str, self_fingerprint: str, *, every: bool
    ) -> list[tuple[str, tuple[str | None, str | None]]]:
        keys: dict[str, tuple[str | None, str | None]] = {}
        for m in self.w.mine(principal_id, self.w.messages):
            row = self.w.statuses.get((principal_id, m.message_id))
            conversation_row = (
                None
                if m.conversation_id is None
                else self.w.conversation_statuses.get((principal_id, m.conversation_id))
            )
            due = (
                every
                or row is None
                or row.rule_version != rule_version
                or row.self_fingerprint != self_fingerprint
                # WP-MS3: the stored override is not the target's active one.
                or row.active_override_event_id
                != self._active_override(principal_id, "message", m.message_id)
                or (
                    m.conversation_id is not None
                    and (
                        None
                        if conversation_row is None
                        else conversation_row.active_override_event_id
                    )
                    != self._active_override(principal_id, "conversation", m.conversation_id)
                )
            )
            if not due:
                continue
            if m.conversation_id is not None:
                keys[m.conversation_id] = (m.conversation_id, None)
            else:
                keys[m.message_id] = (None, m.message_id)
        return sorted(keys.items(), key=lambda pair: pair[0].encode())

    def list_status_due(
        self,
        principal_id: str,
        *,
        rule_version: str,
        self_fingerprint: str,
        every: bool = False,
        after: str | None = None,
        limit: int,
    ) -> tuple[tuple[str | None, str | None], ...]:
        keys = self._due_keys(principal_id, rule_version, self_fingerprint, every=every)
        if after is not None:
            keys = [pair for pair in keys if pair[0].encode() > after.encode()]
        return tuple(key for _, key in keys[:limit])

    def count_status_due(
        self, principal_id: str, *, rule_version: str, self_fingerprint: str, every: bool = False
    ) -> int:
        return len(self._due_keys(principal_id, rule_version, self_fingerprint, every=every))

    def status_summary(
        self,
        principal_id: str,
        *,
        rule_version: str,
        finals_of: Collection[str] = (),
        automated_senders: Sequence[str] = (),
    ) -> CommunicationStatusSummary:
        state = self.get_status_state(principal_id)
        stale = 0
        for m in self.w.mine(principal_id, self.w.messages):
            row = self.w.statuses.get((principal_id, m.message_id))
            if (
                row is None
                or state is None
                or row.rule_version != rule_version
                or row.self_fingerprint != state.self_fingerprint
            ):
                stale += 1
        finals: dict[str, tuple[str, bool]] = {}
        # WP-MCS C1 (F-2): nothing is computed before the first full pass.
        computed = state is not None and state.full_pass_rule_version is not None
        for message_id in sorted(set(finals_of)) if computed else []:
            message = self.w.messages.get((principal_id, message_id))
            if message is None:
                continue
            final = self.final_conversation_status(principal_id, message_id, automated_senders)
            if final is None:
                continue
            deciding: (
                CommunicationMessageStatusRecord | CommunicationConversationStatusRecord | None
            )
            if message.conversation_id is None:
                deciding = self.w.statuses.get((principal_id, message_id))
            else:
                deciding = self.w.conversation_statuses.get((principal_id, message.conversation_id))
            assert state is not None  # `computed`
            finals[message_id] = (
                final,
                deciding is None
                or deciding.rule_version != rule_version
                or deciding.self_fingerprint != state.self_fingerprint,
            )
        return CommunicationStatusSummary(state=state, stale=stale, finals=finals)

    def list_status_views(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationStatusViewRecord, ...]:
        rows = self.w.mine(principal_id, self.w.statuses)
        conversations = {
            r.conversation_id
            for r in rows
            if r.message_id in message_ids and r.conversation_id is not None
        }
        views = []
        for r in sorted(rows, key=lambda r: r.message_id):
            conversation = (
                None
                if r.conversation_id is None
                else self.w.conversation_statuses.get((principal_id, r.conversation_id))
            )
            wanted = r.message_id in message_ids or (
                r.conversation_id in conversations
                and (
                    r.status == "waiting_on_me"
                    or (conversation is not None and conversation.latest_message_id == r.message_id)
                )
            )
            if not wanted:
                continue
            message = self.w.messages[(principal_id, r.message_id)]
            views.append(
                CommunicationStatusViewRecord(
                    status=r,
                    message_time=message.message_time,
                    sender_address=message.sender_address,
                    conversation=conversation,
                    override_reason=self._reason(principal_id, r.active_override_event_id),
                    conversation_override_reason=self._reason(
                        principal_id,
                        None if conversation is None else conversation.active_override_event_id,
                    ),
                )
            )
        return tuple(views)

    def _reason(self, principal_id: str, event_id: str | None) -> str | None:
        event = None if event_id is None else self.w.overrides.get((principal_id, event_id))
        return None if event is None else event.reason

    # --- WP-MS3: the overrides (the migration C uniques and CHECKs, modelled) ----------

    def _tips(
        self, principal_id: str
    ) -> dict[tuple[str, str], CommunicationStatusOverrideEventRecord]:
        events = self.w.mine(principal_id, self.w.overrides)
        superseded = {e.supersedes_event_id for e in events if e.supersedes_event_id is not None}
        return {(e.target_kind, e.target_key): e for e in events if e.event_id not in superseded}

    def _active_override(self, principal_id: str, kind: str, key: str) -> str | None:
        tip = self._tips(principal_id).get((kind, key))
        return None if tip is None or tip.action != "set" else tip.event_id

    def lock_status_writers(self, principal_id: str, *, timeout_ms: int | None = None) -> bool:
        self.w.status_locks.append((principal_id, timeout_ms))
        if timeout_ms is not None and self.w.status_lock_busy:
            return False
        self.w.status_lock_held = True
        return True

    def _locked(self, name: str) -> None:
        """Ruling I-2, modelled: a tip read or a status write needs the writer lock first."""
        if self.w.enforce_status_lock and not self.w.status_lock_held:
            raise AssertionError(f"{name} before lock_status_writers")

    def find_status_target(
        self,
        principal_id: str,
        *,
        message_id: str | None = None,
        conversation_id: str | None = None,
    ) -> tuple[str, str | None] | None:
        if (message_id is None) == (conversation_id is None):
            raise ValueError("exactly one target")
        found = sorted(
            (
                (m.message_id, m.conversation_id)
                for m in self.w.mine(principal_id, self.w.messages)
                if (
                    m.message_id == message_id
                    if message_id is not None
                    else m.conversation_id == conversation_id
                )
            ),
            key=lambda pair: pair[0].encode(),
        )
        return found[0] if found else None

    def list_status_override_tips(
        self,
        principal_id: str,
        *,
        message_ids: Sequence[str] = (),
        conversation_ids: Sequence[str] = (),
    ) -> tuple[CommunicationStatusOverrideEventRecord, ...]:
        self._locked("list_status_override_tips")
        wanted = {("message", m) for m in message_ids} | {
            ("conversation", c) for c in conversation_ids
        }
        tips = self._tips(principal_id)
        return tuple(tips[key] for key in sorted(tips) if key in wanted)

    def get_status_override_by_key(
        self, principal_id: str, idempotency_key: str
    ) -> CommunicationStatusOverrideEventRecord | None:
        return next(
            (
                e
                for e in self.w.mine(principal_id, self.w.overrides)
                if e.idempotency_key == idempotency_key
            ),
            None,
        )

    def append_status_override_event(
        self, principal_id: str, event: CommunicationStatusOverrideEventRecord
    ) -> bool:
        self.w.write("append_status_override_event")
        violations = override_event_violations(event)
        if (
            event.target_kind == "message"
            and (principal_id, event.target_key) not in self.w.messages
        ):
            violations.append("an_override_names_a_message_of_its_principal")
        events = self.w.mine(principal_id, self.w.overrides)
        if event.supersedes_event_id is not None:
            prior = self.w.overrides.get((principal_id, event.supersedes_event_id))
            if prior is None or (prior.target_kind, prior.target_key) != (
                event.target_kind,
                event.target_key,
            ):
                violations.append("an_override_supersedes_an_event_of_its_target")
        if violations:
            raise GuardRefusalError(violations[0])
        if (principal_id, event.event_id) in self.w.overrides:
            return False
        if any(e.idempotency_key == event.idempotency_key for e in events):
            return False
        if event.supersedes_event_id is not None and any(
            e.supersedes_event_id == event.supersedes_event_id for e in events
        ):
            return False
        if event.supersedes_event_id is None and any(
            e.supersedes_event_id is None
            and (e.target_kind, e.target_key) == (event.target_kind, event.target_key)
            for e in events
        ):
            return False
        self.w.overrides[(principal_id, event.event_id)] = event
        return True

    def final_conversation_status(
        self, principal_id: str, message_id: str, automated: Sequence[str]
    ) -> str | None:
        """The stage-B filter's Python twin over the world (`_status_filter`'s fake)."""
        message = self.w.messages[(principal_id, message_id)]
        automated_set = frozenset(automated)

        def final(row: CommunicationMessageStatusRecord) -> str:
            sender = self.w.messages[(principal_id, row.message_id)].sender_address
            knocked = (
                row.status == "waiting_on_me"
                and row.automation_sensitive
                and sender is not None
                and sender in automated_set
            )
            return "no_action_needed" if knocked else row.status

        if message.conversation_id is None:
            own = self.w.statuses.get((principal_id, message_id))
            return None if own is None else final(own)
        members = [
            r
            for r in self.w.mine(principal_id, self.w.statuses)
            if r.conversation_id == message.conversation_id
        ]
        conversation = self.w.conversation_statuses.get((principal_id, message.conversation_id))
        if conversation is not None and conversation.active_override_event_id is not None:
            return conversation.status
        if any(final(r) == "waiting_on_me" for r in members):
            return "waiting_on_me"
        if conversation is None:
            return None
        latest = self.w.statuses.get((principal_id, conversation.latest_message_id))
        return None if latest is None else final(latest)

    # --- the WP4 reads: the plain ones modelled; the SQL ones canned on the world ----------

    def search_query_shape(self, query: str) -> CommunicationSearchQueryShape:
        self.w.search_queries.append(query)
        return self.w.query_shape

    def search_messages(
        self, principal_id: str, query: CommunicationSearchQuery
    ) -> tuple[CommunicationSearchRow, ...]:
        self.w.search_calls.append(query)
        rows = self.w.search_rows
        if query.statuses:
            rows = [
                row
                for row in rows
                if self.final_conversation_status(
                    principal_id, row.message_id, query.automated_senders
                )
                in query.statuses
            ]
        return tuple(rows[: query.limit])

    def list_message_lanes(
        self, principal_id: str, message_ids: Sequence[str], *, only: Sequence[str] | None = None
    ) -> Mapping[str, tuple[tuple[str, str], ...]]:
        lanes: dict[str, set[tuple[str, str]]] = {}
        for (owner, _), item in self.w.items.items():
            if owner != principal_id or item.message_id not in message_ids:
                continue
            for observation in self.w.mine(principal_id, self.w.observations):
                if observation.item_id == item.item_id and (
                    only is None or observation.snapshot_id in only
                ):
                    lanes.setdefault(item.message_id, set()).add(
                        (observation.folder_role, observation.lane_verification)
                    )
        return {message_id: tuple(sorted(found)) for message_id, found in lanes.items()}

    def list_open_provider_ids(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> Mapping[str, str]:
        # The SQL rule: per message, the item whose newest observation's snapshot
        # was first seen last, then the lowest item id.
        best: dict[str, tuple[datetime, str, str]] = {}
        for (owner, _), item in self.w.items.items():
            if owner != principal_id or item.message_id not in message_ids:
                continue
            seen = [
                snapshot.first_seen_at
                for observation in self.w.mine(principal_id, self.w.observations)
                if observation.item_id == item.item_id
                and (snapshot := self.w.snapshots.get((principal_id, observation.snapshot_id)))
                is not None
            ]
            if not seen:
                continue
            candidate = (max(seen), item.item_id, item.provider_id)
            held = best.get(item.message_id)
            if held is None or (candidate[0], held[1]) > (held[0], candidate[1]):
                best[item.message_id] = candidate
        return {message_id: chosen[2] for message_id, chosen in best.items()}

    def list_text_known(
        self, principal_id: str, message_ids: Sequence[str], snapshot_ids: Sequence[str]
    ) -> frozenset[str]:
        raise NotImplementedError("proved on PostgreSQL only")

    def text_snapshots(self, principal_id: str, message_ids: Sequence[str]) -> Mapping[str, str]:
        raise NotImplementedError("proved on PostgreSQL only")

    def count_text_replaced(
        self,
        principal_id: str,
        snapshot_ids: Sequence[str],
        *,
        from_utc: datetime | None,
        to_utc: datetime | None,
    ) -> int:
        raise NotImplementedError("proved on PostgreSQL only")

    def list_messages(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> tuple[CommunicationMessageRecord, ...]:
        return tuple(
            m for m in self.w.mine(principal_id, self.w.messages) if m.message_id in message_ids
        )

    def list_conversation_page(
        self,
        principal_id: str,
        conversation_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[CommunicationMessageRecord, ...]:
        rows = sorted(
            (
                m
                for m in self.w.mine(principal_id, self.w.messages)
                if m.conversation_id == conversation_id
            ),
            key=lambda m: (m.message_time, m.message_id),
        )
        if after is not None:
            rows = [m for m in rows if (m.message_time, m.message_id) > after]
        return tuple(rows[:limit])

    def count_identifier_version_pending(self, principal_id: str, version: str) -> int:
        return sum(
            1
            for m in self.w.mine(principal_id, self.w.messages)
            if m.identifiers_version != version
        )

    def list_search_text_versions(self, principal_id: str) -> tuple[str, ...]:
        return tuple(
            sorted(
                {
                    m.projection.search_text_version
                    for m in self.w.mine(principal_id, self.w.messages)
                }
            )
        )

    # --- the WP5 context reads: the plain ones modelled; the statement canned -------------

    def context_self_addresses(
        self, principal_id: str, *, limit: int
    ) -> CommunicationSelfAddresses:
        # `self_from_sent_lane_v3` (C2): each `sent` observation's own acting
        # addresses (its `sender` when non-empty, else its `from`), in its tier.
        verified: dict[str, bool] = {}
        for observation in self.w.mine(principal_id, self.w.observations):
            if observation.folder_role != "sent":
                continue
            tier = observation.lane_verification == "verified"
            for address in _acting(observation):
                verified[address] = verified.get(address, False) or tier
        any_verified = any(verified.values())
        owners = sorted(a for a, v in verified.items() if v == any_verified)
        return CommunicationSelfAddresses(
            addresses=tuple(owners[:limit]), total=len(owners), verified=any_verified
        )

    def bridge_participant_addresses(
        self, principal_id: str, *, pattern: str, limit: int
    ) -> tuple[str, ...]:
        found = {
            p.address
            for p in self.w.mine(principal_id, self.w.participants)
            if re.search(pattern, p.address)
        }
        return tuple(sorted(found)[:limit])

    def title_term_frequencies(
        self, principal_id: str, terms: Sequence[str]
    ) -> TitleTermFrequencies:
        """Canned when `title_frequencies` is set; else each term as a whole word, any case.

        The model has no stemmer: it agrees with PostgreSQL's `english` match
        only for a word the stemmer leaves whole on both sides (the parity
        test asks only such words).
        """
        self.w.title_frequency_calls.append(tuple(terms))
        if self.w.title_frequencies is not None:
            return self.w.title_frequencies
        visible = self.w.mine(principal_id, self.w.messages)
        words = [
            set(
                re.findall(
                    r"[^\W_]+", f"{m.subject or ''} {m.projection.search_text or ''}".lower()
                )
            )
            for m in visible
        ]
        return TitleTermFrequencies(
            total=len(visible),
            by_term={t: sum(1 for held in words if t.lower() in held) for t in sorted(set(terms))},
        )

    def context_candidates(
        self, principal_id: str, query: MeetingContextCandidateQuery
    ) -> tuple[MeetingContextCandidateRow, ...]:
        self.w.context_calls.append(query)
        ordinals = {meeting.ordinal for meeting in query.meetings}
        if query.after is not None:
            return self._context_after(ordinals, query)
        kept: dict[int, int] = {}
        rows: list[MeetingContextCandidateRow] = []
        for row in self.w.context_rows:
            if row.ordinal in ordinals and kept.get(row.ordinal, 0) < query.limit:
                kept[row.ordinal] = kept.get(row.ordinal, 0) + 1
                rows.append(row)
        return tuple(rows)

    def _context_after(
        self, ordinals: Collection[int], query: MeetingContextCandidateQuery
    ) -> tuple[MeetingContextCandidateRow, ...]:
        """WP-CTXPAGE: the canned rows (in their order) after the one the cursor names.

        The canned rows stand for the representatives in rank order; the
        statement's whole-set ids move to the page's first row, as in SQL.
        """
        assert query.after is not None
        last = query.after[5]
        rows: list[MeetingContextCandidateRow] = []
        for ordinal in sorted(ordinals):
            mine = [row for row in self.w.context_rows if row.ordinal == ordinal]
            ids = next((row.matched_message_ids for row in mine if row.matched_message_ids), ())
            names = [row.message_id for row in mine]
            following = mine[names.index(last) + 1 :] if last in names else mine
            for n, row in enumerate(following[: query.limit]):
                rows.append(
                    replace(
                        row,
                        after_total=len(following),
                        matched_message_ids=ids if n == 0 else (),
                        after_message_ids=(
                            tuple(r.message_id for r in following) if n == 0 else ()
                        ),
                    )
                )
        return tuple(rows)

    def list_message_identifiers(
        self, principal_id: str, message_ids: Sequence[str], *, kind: str, version: str
    ) -> Mapping[str, tuple[str, ...]]:
        found: dict[str, set[str]] = {}
        for identifier in self.w.mine(principal_id, self.w.identifiers):
            if (
                identifier.message_id in message_ids
                and identifier.kind == kind
                and identifier.extractor_version == version
            ):
                found.setdefault(identifier.message_id, set()).add(identifier.value)
        return {message_id: tuple(sorted(values)) for message_id, values in sorted(found.items())}


class IngestUnitOfWork(FakeUnitOfWork):
    """`FakeUnitOfWork` with the two WP3a planes modelled, and real rollback."""

    def __init__(self, world: IngestWorld, meetings: World | None = None) -> None:
        # `meetings`: a shared general `World` (the WP3b-S3 applier reads the
        # ingestion plane beside the Meeting and staging planes); fresh otherwise.
        super().__init__(World() if meetings is None else meetings)
        self._ingest_world = world
        self._saved: dict[str, Any] | None = None

    def __enter__(self) -> UnitOfWork:
        self._saved = {name: copy.copy(getattr(self._ingest_world, name)) for name in _ROWS}
        return super().__enter__()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        super().__exit__(exc_type, exc, traceback)
        self._ingest_world.status_lock_held = False  # a transaction-scoped lock
        if exc is None:
            self._ingest_world.commits += 1
        else:
            self._ingest_world.rollbacks += 1
            assert self._saved is not None
            for name, saved in self._saved.items():
                setattr(self._ingest_world, name, saved)
        self._saved = None

    @property
    def ingestion(self) -> IngestionRepository:
        return FakeIngestion(self._ingest_world)

    @property
    def communications(self) -> CommunicationsRepository:
        return FakeCommunications(self._ingest_world)


def unit_of_work_factory(world: IngestWorld) -> Callable[[], UnitOfWork]:
    return lambda: IngestUnitOfWork(world)


# ---- the file workspace store ------------------------------------------------------


@dataclass
class _File:
    data: bytes
    generation: int


class _Reader(FileWorkspaceReader):
    def __init__(self, store: FakeStore, path: str, version: str) -> None:
        self._store = store
        self._path = path
        self.version = version
        self.size = len(store.files[path].data)
        self.closed = False

    def _check(self) -> None:
        if self._store.version_of(self._path) != self.version:
            raise FilesRefusal("path", FilesReason.EXTERNAL_CHANGE_DETECTED)

    def read_range(self, start: int, length: int) -> Iterator[bytes]:
        self._check()
        data = self._store.files[self._path].data[start : start + length]
        hook = self._store.during_read.pop(self._path, None)
        for offset in range(0, len(data), 7):
            if offset and hook is not None:
                hook()
                hook = None
                self._check()
            yield data[offset : offset + 7]

    def sha256(self) -> str:
        self._check()
        return hashlib.sha256(self._store.files[self._path].data).hexdigest()

    def close(self) -> None:
        self.closed = True


class FakeStore(FileWorkspaceStore):
    """The read path over `files` (path -> bytes); every other method fails the test."""

    def __init__(self, page_size: int | None = None) -> None:
        self.files: dict[str, _File] = {}
        self.calls: list[str] = []
        self.page_size = page_size
        #: path -> a callable run once mid-read (to change a file while it is read).
        self.during_read: dict[str, Callable[[], None]] = {}
        self._generation = 0

    def put(self, path: str, data: bytes) -> None:
        self._generation += 1
        self.files[path] = _File(data, self._generation)

    def remove(self, path: str) -> None:
        del self.files[path]

    def version_of(self, path: str) -> str:
        file = self.files[path]
        return f"fv1_{file.generation:08d}_{len(file.data)}"

    def _entry(self, path: str) -> FileWorkspaceEntry:
        file = self.files[path]
        return FileWorkspaceEntry(
            path=path,
            name=path.rsplit("/", 1)[-1],
            kind=EntryKind.FILE,
            size=len(file.data),
            mtime_ns=file.generation,
            ctime_ns=file.generation,
            version=self.version_of(path),
        )

    def list_directory(
        self, path: str, *, after: str | None = None, page_size: int = 200
    ) -> FileWorkspacePage:
        self.calls.append("list_directory")
        size = self.page_size or page_size
        prefix = f"{path}/" if path else ""
        names: set[str] = set()
        directories: set[str] = set()
        for full in self.files:
            if not full.startswith(prefix):
                continue
            rest = full[len(prefix) :]
            if "/" in rest:
                directories.add(rest.split("/", 1)[0])
            else:
                names.add(rest)
        if path and not (names or directories):
            raise FilesRefusal("path", FilesReason.NOT_FOUND)
        entries: list[FileWorkspaceEntry] = []
        for name in sorted(names | directories):
            if after is not None and name <= after:
                continue
            if name in names:
                entries.append(self._entry(prefix + name))
            else:
                entries.append(
                    FileWorkspaceEntry(
                        path=prefix + name,
                        name=name,
                        kind=EntryKind.DIRECTORY,
                        size=None,
                        mtime_ns=0,
                        ctime_ns=0,
                        version="fv1_dir",
                    )
                )
        page = entries[:size]
        more = len(entries) > size
        return FileWorkspacePage(tuple(page), next_after=page[-1].name if more else None)

    def stat(self, path: str, *, include_sha256: bool = False) -> FileWorkspaceEntry:
        self.calls.append("stat")
        if path not in self.files:
            raise FilesRefusal("path", FilesReason.NOT_FOUND)
        return self._entry(path)

    def open_download(self, path: str, *, expected_version: str) -> FileWorkspaceReader:
        self.calls.append("open_download")
        if path not in self.files:
            raise FilesRefusal("path", FilesReason.NOT_FOUND)
        if self.version_of(path) != expected_version:
            raise FilesRefusal("path", FilesReason.EXTERNAL_CHANGE_DETECTED)
        return _Reader(self, path, expected_version)


def _forbidden(name: str) -> Callable[..., object]:
    def refuse(self: FakeStore, *args: object, **kwargs: object) -> object:
        self.calls.append(name)
        raise AssertionError(f"the ingestion lifecycle called FileWorkspaceStore.{name}")

    return refuse


for _name in sorted(FakeStore.__abstractmethods__):
    setattr(FakeStore, _name, _forbidden(_name))
FakeStore.__abstractmethods__ = frozenset()
