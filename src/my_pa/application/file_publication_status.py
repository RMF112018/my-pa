"""BWFP WP6: the status of a publication, page by page.

Every page of one answer shows the same moment: a page is read in one database
snapshot, however much is done meanwhile. The first page keeps what it saw
if more pages follow, and the cursor names that for five minutes from the first
page; then the client starts again. A settled publication no longer changes, so
its pages are read from its rows and its cursors last as long as its receipts.

An assigned observer (WP7) gets the same moment without what only its creator can
use: no pending request, generation, offset or manifest digest.

A cursor carries no authority. Whoever sends one is checked as for a first page,
and it only fits the publication, page size and filter it was given for.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from my_pa.application.file_publication import PublicationCreator, full_path
from my_pa.contracts.file_publications import (
    FilePublicationItemRecord,
    FilePublicationParentRecord,
    FilePublicationRecord,
    FilePublicationRepository,
    FilePublicationSnapshotRecord,
    ObservedScope,
)
from my_pa.contracts.ports import UnitOfWork
from my_pa.domain.files.publication import (
    CURSOR_TTL_SECONDS,
    RECEIPT_RETENTION_SECONDS,
    PublicationRefusal,
)
from my_pa.domain.files.publication_ledger import TERMINAL_STATES, PublicationLimits
from my_pa.domain.files.vocabulary import PAGE_SIZE

__all__ = ["FilePublicationStatus"]

#: Answers of one publication one client can page through at the same time. One
#: that starts more gets `cursor_expired` on the oldest, and starts that one again.
_MOST_SNAPSHOTS: Final = 16
#: `<snapshot, or "settled">.<first row of the page>.<what it fits>`
_CURSOR: Final = re.compile(r"\A(settled|[0-9a-f]{32})\.([1-9][0-9]{0,3})\.([0-9a-f]{16})\Z")

#: `<microseconds since 1970 when it began>.<publication>`: the last one listed.
_LIST_CURSOR: Final = re.compile(r"\A([1-9][0-9]{0,15})\.(fwpub_[A-Za-z0-9]{8,64})\Z")
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
#: What an observer is not shown: it could only serve to act on the publication.
_CREATORS_HEADER: Final = frozenset({"manifest_sha256"})
_CREATORS_ROW: Final = frozenset({"pending_change_id", "generation", "offset", "retryable"})


def _derived(prefix: str, *parts: str) -> str:
    """An opaque id that is the same on every page and after every restart."""
    encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return f"{prefix}_{hashlib.sha256(encoded).hexdigest()[:32]}"


def _instant(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class _Rows:
    publication: FilePublicationRecord
    parents: Sequence[FilePublicationParentRecord]
    items: Sequence[FilePublicationItemRecord]


def _seen(rows: _Rows, installed: Mapping[str, str | None], at: datetime) -> dict[str, Any]:
    """Everything a page shows that can still change, by the rows' own order.

    `installed` has the items whose last attempt proved an install, and the
    attempt that observed it, if one did.
    """
    publication = rows.publication
    ends = publication.settled_at
    return {
        "observed_at": _instant(at),
        "state": publication.state,
        "revision": publication.revision,
        "cancelled": publication.fence == "cancelled",
        "touched_at": _instant(publication.touched_at),
        "settled_at": None if ends is None else _instant(ends),
        "parents": [[each.outcome, each.pending_change_id] for each in rows.parents],
        "items": [
            {
                "state": each.state,
                "reason": each.reason,
                "generation": each.generation,
                "offset": each.received_bytes,
                "pending_change_id": each.pending_change_id,
                "installed": each.item_id in installed,
                "attempt": installed.get(each.item_id),
                "version": each.installed_version,
                "observed_at": None if each.observed_at is None else _instant(each.observed_at),
            }
            for each in rows.items
        ],
    }


class FilePublicationStatus:
    """The `files.publication.status` answer (contract `status.response`)."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], UnitOfWork],
        limits: PublicationLimits,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._unit_of_work = unit_of_work
        self._idle: Final = timedelta(seconds=limits.idle_expiry_seconds)
        self._clock = clock

    def page(
        self,
        creator: PublicationCreator,
        publication_id: str,
        *,
        cursor: str | None = None,
        page_size: int = PAGE_SIZE,
        states: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """One page, for the client that began it and is allowed to read it now."""
        now = self._clock()
        with self._moment() as repository:
            publication = self._readable(repository, creator, publication_id, now)
            answer, kept = self._answer(
                repository, publication, now, None, cursor, page_size, states
            )
        self._keep(publication.owner_principal_id, kept)
        return answer

    def observed_page(
        self,
        principal_id: str,
        observer_ref: str,
        scopes: Sequence[ObservedScope],
        publication_id: str,
        *,
        cursor: str | None = None,
        page_size: int = PAGE_SIZE,
        states: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """One page for an assigned observer; anything else is one `not_found`."""
        now = self._clock()
        with self._moment() as repository:
            publication = repository.get(principal_id, publication_id)
            if (
                publication is None
                or observer_ref not in repository.observers(principal_id, publication_id)
                or not any(
                    scope.covers(
                        publication.workspace_id,
                        publication.client_ref,
                        publication.destination_root,
                    )
                    for scope in scopes
                )
            ):
                raise PublicationRefusal("publication_id", "not_found")
            self._retained(publication, now)
            answer, kept = self._answer(
                repository, publication, now, observer_ref, cursor, page_size, states
            )
        self._keep(principal_id, kept)
        rows = [
            {name: value for name, value in row.items() if name not in _CREATORS_ROW}
            for row in answer["rows"]
        ]
        shown = {name: value for name, value in answer.items() if name not in _CREATORS_HEADER}
        return {**shown, "rows": rows}

    def observed_list(
        self,
        principal_id: str,
        observer_ref: str,
        scopes: Sequence[ObservedScope],
        *,
        cursor: str | None = None,
        page_size: int = PAGE_SIZE,
    ) -> dict[str, Any]:
        """The publications this observer may read now, newest first, without any path."""
        now = self._clock()
        before = None
        if cursor is not None:
            match = _LIST_CURSOR.match(cursor)
            if match is None:
                raise PublicationRefusal("cursor", "invalid_cursor")
            before = (_EPOCH + timedelta(microseconds=int(match[1])), match[2])
        with self._unit_of_work() as unit_of_work:
            found = unit_of_work.file_publications.observed(
                principal_id,
                observer_ref,
                scopes,
                settled_since=now - timedelta(seconds=RECEIPT_RETENTION_SECONDS),
                before=before,
                limit=page_size + 1,
            )
        shown = found[:page_size]
        following = None
        if len(found) > page_size:
            began = (shown[-1].created_at - _EPOCH) // timedelta(microseconds=1)
            following = f"{began}.{shown[-1].publication_id}"
        return {
            "observed_at": _instant(now),
            "publications": [
                {
                    "publication_id": each.publication_id,
                    "workspace_id": each.workspace_id,
                    "state": each.state,
                    "terminal": each.state in TERMINAL_STATES,
                    "began_at": _instant(each.created_at),
                    "files": each.files,
                }
                for each in shown
            ],
            "next_cursor": following,
        }

    def watched(self, creator: PublicationCreator, publication_id: str) -> bool:
        """Whether anyone was made an observer of it when it began."""
        with self._unit_of_work() as unit_of_work:
            repository = unit_of_work.file_publications
            return bool(repository.observers(creator.principal_id, publication_id))

    def _answer(
        self,
        repository: FilePublicationRepository,
        publication: FilePublicationRecord,
        now: datetime,
        observer_ref: str | None,
        cursor: str | None,
        page_size: int,
        states: Sequence[str] | None,
    ) -> tuple[dict[str, Any], FilePublicationSnapshotRecord | None]:
        """The page, and the snapshot its cursor names if that is new."""
        owner, publication_id = publication.owner_principal_id, publication.publication_id
        fits = _derived(
            "", observer_ref or "", publication_id, str(page_size), *sorted(states or ())
        )[1:17]
        pinned, start = ("", 0) if cursor is None else self._opened(cursor, fits)
        rows = self._rows(repository, publication)
        if pinned and pinned != "settled":
            kept = repository.snapshot(owner, publication_id, pinned)
            if kept is None or now - kept.taken_at > timedelta(seconds=CURSOR_TTL_SECONDS):
                raise PublicationRefusal("cursor", "cursor_expired")
            if kept.observer_ref != observer_ref:
                raise PublicationRefusal("cursor", "invalid_cursor")
            seen = kept.seen
        else:
            if pinned and publication.state not in TERMINAL_STATES:
                raise PublicationRefusal("cursor", "invalid_cursor")
            installed = {
                each.item_id: each.attempt_id if each.outcome == "verified" else None
                for each in repository.attempts(owner, publication_id)
                if each.installed
            }
            seen = _seen(rows, installed, now)
        shown = [
            (number, state)
            for number, state in enumerate(
                [outcome for outcome, _change in seen["parents"]]
                + [item["state"] for item in seen["items"]]
            )
            if states is None or state in states
        ]
        following = fresh = None
        if start and start >= len(shown):
            raise PublicationRefusal("cursor", "invalid_cursor")
        if start + page_size < len(shown):
            if publication.state in TERMINAL_STATES and pinned in {"", "settled"}:
                pinned = "settled"
            elif not pinned:
                pinned = secrets.token_hex(16)
                fresh = FilePublicationSnapshotRecord(
                    pinned, publication_id, now, seen, observer_ref
                )
            following = f"{pinned}.{start + page_size}.{fits}"
        answer = {
            **self._header(rows, seen),
            "rows": [self._row(rows, seen, n) for n, _ in shown[start : start + page_size]],
            "next_cursor": following,
        }
        return answer, fresh

    @contextmanager
    def _moment(self) -> Iterator[FilePublicationRepository]:
        """The rows of one moment, to read only."""
        with self._unit_of_work() as unit_of_work:
            unit_of_work.file_publications.one_moment()
            yield unit_of_work.file_publications

    def _keep(self, principal_id: str, snapshot: FilePublicationSnapshotRecord | None) -> None:
        if snapshot is not None:
            with self._unit_of_work() as unit_of_work:
                unit_of_work.file_publications.keep_snapshot(
                    principal_id,
                    snapshot,
                    before=snapshot.taken_at - timedelta(seconds=CURSOR_TTL_SECONDS),
                    most=_MOST_SNAPSHOTS,
                )

    def summary(self, creator: PublicationCreator, publication_id: str) -> dict[str, Any]:
        """A status answer without its rows: what the other operations report as well."""
        now = self._clock()
        with self._moment() as repository:
            publication = self._readable(repository, creator, publication_id, now)
            rows = self._rows(repository, publication)
        return self._header(rows, _seen(rows, {}, now))

    @staticmethod
    def _readable(
        repository: FilePublicationRepository,
        creator: PublicationCreator,
        publication_id: str,
        now: datetime,
    ) -> FilePublicationRecord:
        publication = repository.get(creator.principal_id, publication_id)
        if publication is None or publication.client_ref != creator.client_ref:
            raise PublicationRefusal("publication_id", "not_found")
        FilePublicationStatus._retained(publication, now)
        return publication

    @staticmethod
    def _retained(publication: FilePublicationRecord, now: datetime) -> None:
        settled = publication.settled_at
        if settled is not None and now - settled > timedelta(seconds=RECEIPT_RETENTION_SECONDS):
            raise PublicationRefusal("publication_id", "expired_intent")

    @staticmethod
    def _rows(repository: FilePublicationRepository, publication: FilePublicationRecord) -> _Rows:
        owner, name = publication.owner_principal_id, publication.publication_id
        return _Rows(publication, repository.parents(owner, name), repository.items(owner, name))

    @staticmethod
    def _opened(cursor: str, fits: str) -> tuple[str, int]:
        found = _CURSOR.match(cursor)
        if found is None or found[3] != fits:
            raise PublicationRefusal("cursor", "invalid_cursor")
        return found[1], int(found[2])

    def _header(self, rows: _Rows, seen: Mapping[str, Any]) -> dict[str, Any]:
        publication, state, settled = rows.publication, seen["state"], seen["settled_at"]
        expires = datetime.fromisoformat(seen["touched_at"]) + self._idle
        retained = timedelta(seconds=RECEIPT_RETENTION_SECONDS)
        return {
            "publication_id": publication.publication_id,
            "manifest_sha256": publication.manifest_sha256,
            "state": state,
            "terminal": state in TERMINAL_STATES,
            "cancel_requested": seen["cancelled"] and state not in TERMINAL_STATES,
            "revision": seen["revision"],
            "observed_at": seen["observed_at"],
            "expires_at": _instant(expires) if state == "OPEN" else None,
            "retained_until": None
            if settled is None
            else _instant(datetime.fromisoformat(settled) + retained),
            "files": publication.files,
            "verified_bytes": sum(
                item.byte_length
                for item, now in zip(rows.items, seen["items"], strict=True)
                if now["state"] == "verified"
            ),
            "item_counts": dict(Counter(item["state"] for item in seen["items"])),
            "parent_counts": dict(Counter(outcome for outcome, _change in seen["parents"])),
        }

    @staticmethod
    def _row(rows: _Rows, seen: Mapping[str, Any], number: int) -> dict[str, Any]:
        publication = rows.publication
        if number < len(rows.parents):
            parent = rows.parents[number]
            outcome, change = seen["parents"][number]
            within = [each.parent_path for each in rows.parents]
            within += [each.parent_path for each in rows.items]
            return {
                "row": "parent",
                "parent_id": _derived("fwpar", publication.publication_id, parent.path),
                "relative_path": parent.path,
                "outcome": outcome,
                "dependents": within.count(parent.path),
                "pending_change_id": change,
            }
        number -= len(rows.parents)
        item, now = rows.items[number], seen["items"][number]
        receipt = None
        if now["state"] == "verified":
            receipt = {
                "install_receipt_id": _derived("fwirc", now["attempt"]),
                "path": full_path(publication.destination_root, item.relative_path),
                "version": now["version"],
                "byte_length": item.byte_length,
                "sha256": item.sha256,
                "observed_at": now["observed_at"],
                "attested_by": "service",
            }
        return {
            "row": "item",
            "item_id": item.item_id,
            "relative_path": item.relative_path,
            "intent": item.intent,
            "state": now["state"],
            "reason": now["reason"],
            "retryable": now["state"] == "retryable_error",
            # What was proved: an `indeterminate` item may be there and is not said to be.
            "installed": now["installed"] and now["state"] in {"verified", "applied_unverified"},
            "generation": now["generation"],
            "offset": now["offset"],
            "pending_change_id": now["pending_change_id"],
            "receipt": receipt,
        }
