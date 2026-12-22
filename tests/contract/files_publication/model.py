"""An in-memory reference of the publication state tables, for the transition vectors.

It is the contract's oracle, not a server: no authorization, database, bytes or
filesystem. A vector passing here shows the frozen tables are consistent and
executable, never that a deployed service behaves so.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from my_pa.domain.files.publication import (
    CURSOR_TTL_SECONDS,
    MAX_GENERATIONS,
    RECEIPT_RETENTION_SECONDS,
    KeyDecision,
    decide_request_key,
    settle,
)

IDLE_EXPIRY_SECONDS = 24 * 3600
_TERMINAL = frozenset({"VERIFIED", "PARTIAL", "FAILED", "CANCELLED", "EXPIRED"})


@dataclass
class Item:
    state: str = "declared"
    reason: str | None = None
    generation: int = 0
    ticket_expires_at: int = 0
    offset: int = 0
    prior_stage: str | None = None


@dataclass
class Publication:
    manifest: str
    items: dict[str, Item]
    parents: dict[str, str]
    touched_at: int
    state: str = "OPEN"
    fence: str | None = None
    revision: int = 1
    settled_at: int | None = None
    #: `(item_id, issuance_id)` to the entry's fingerprint and the generation it got.
    issued: dict[tuple[str, str], tuple[str, int]] = field(default_factory=dict)
    cursors: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshots: dict[int, list[tuple[str, str]]] = field(default_factory=dict)


class Model:
    """One workspace's publications, keyed by `(creator, request key)`."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], Publication] = {}
        self.current: tuple[str, str] = ("", "")

    @property
    def publication(self) -> Publication:
        return self.records[self.current]

    def step(self, op: str, args: Mapping[str, Any], now: int) -> dict[str, Any]:
        answer: dict[str, Any] = getattr(self, f"_{op}")(now=now, **args)
        return answer

    # ---- begin ---------------------------------------------------------------------

    def _begin(
        self,
        *,
        now: int,
        key: str,
        manifest: str,
        items: list[str],
        parents: list[str] | None = None,
        creator: str = "client-a",
    ) -> dict[str, Any]:
        scope = (creator, key)
        held = self.records.get(scope)
        decision = decide_request_key(
            key,
            manifest,
            now=now,
            retained_manifest_sha256=None if held is None else held.manifest,
            settled_at=None if held is None else held.settled_at,
        )
        if decision not in (KeyDecision.ADMIT, KeyDecision.REPLAY):
            return {"error": decision.value}
        if decision is KeyDecision.ADMIT:
            self.records[scope] = Publication(
                manifest=manifest,
                items={item: Item() for item in items},
                parents=dict.fromkeys(parents or [], "waiting_parent"),
                touched_at=now,
            )
        self.current = scope
        return {"replayed": decision is KeyDecision.REPLAY, "state": self.publication.state}

    # ---- stage ---------------------------------------------------------------------

    def _expire_idle(self, now: int) -> None:
        record = self.publication
        if record.state == "OPEN" and now - record.touched_at > IDLE_EXPIRY_SECONDS:
            record.fence = "expired"
            self._fence_items("expired")
            self._settled("EXPIRED", now)

    def _fence_items(self, state: str) -> None:
        for item in self.publication.items.values():
            if item.state in {"declared", "receiving", "staged", "waiting_parent"}:
                item.prior_stage = item.state.upper()
                item.state = state
        for name, outcome in self.publication.parents.items():
            if outcome in {"waiting_parent", "pending"}:
                self.publication.parents[name] = "cancelled"

    def _settled(self, state: str, now: int) -> None:
        record = self.publication
        record.state = state
        record.revision += 1
        if state in _TERMINAL:
            record.settled_at = now

    def _fenced(self, item: Item) -> dict[str, Any] | None:
        """The publication's actual state, which every stage answer reports first."""
        state = self.publication.state
        if state == "OPEN":
            return None
        if state in {"CANCELLED", "EXPIRED"}:
            return {"disposition": state, "prior_stage": item.prior_stage}
        if self.publication.fence is not None:
            return {"disposition": "CANCEL_REQUESTED", "item_state": item.state}
        return {"disposition": "SEALED", "item_state": item.state}

    def _stage(self, *, now: int, manifest: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        self._expire_idle(now)
        record = self.publication
        ids = [entry.get("item_id") for entry in items]
        if any(not entry.get("issuance_id") for entry in items):
            return {"error": "missing_field"}
        if len(set(ids)) != len(ids):
            return {"error": "duplicate_item_id"}
        if manifest != record.manifest:
            return {"error": "intent_conflict"}
        return {
            "results": [
                {"index": index, "item_id": entry["item_id"], **self._stage_one(entry, now)}
                for index, entry in enumerate(items)
            ]
        }

    def _stage_one(self, entry: Mapping[str, Any], now: int) -> dict[str, Any]:
        record = self.publication
        item = record.items.get(entry["item_id"])
        if item is None:
            return {"disposition": "UNKNOWN_ITEM"}
        fenced = self._fenced(item)
        if fenced is not None:
            return fenced
        fingerprint = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
        issuance = (entry["item_id"], entry["issuance_id"])
        known = record.issued.get(issuance)
        if known is not None and known[0] != fingerprint:
            return {"disposition": "INTENT_CONFLICT"}
        if item.state == "staged":
            matches = entry.get("matches", True)
            return {"disposition": "STAGED" if matches else "INTENT_CONFLICT"}
        live = {"generation": item.generation, "offset": item.offset}
        if known is not None:
            if known[1] != item.generation:
                return {"disposition": "SUPERSEDED", "issued_generation": known[1], **live}
            if now >= item.ticket_expires_at:
                return {"disposition": "TICKET_EXPIRED", **live}
            return {"disposition": "ALREADY_ISSUED", **live}
        if entry["expected_generation"] != item.generation:
            return {"disposition": "GENERATION_CONFLICT", **live}
        if entry.get("text") is not None:
            if not entry.get("matches", True):
                return {"disposition": "DIGEST_MISMATCH"}
            item.state = "staged"
            record.issued[issuance] = (fingerprint, item.generation)
            record.touched_at = now
            return {"disposition": "STAGED"}
        if item.generation >= MAX_GENERATIONS:
            return {"disposition": "ROTATION_LIMIT", **live}
        item.generation += 1
        item.state = "receiving"
        item.ticket_expires_at = now + entry.get("ttl", 3600)
        record.issued[issuance] = (fingerprint, item.generation)
        record.touched_at = now
        return {
            "disposition": "ISSUED",
            "generation": item.generation,
            "offset": item.offset,
            "token": True,
        }

    def _write(self, *, now: int, item: str, generation: int, offset: int) -> dict[str, Any]:
        """A byte-route append reaching `offset`; no wire operation of its own."""
        self._expire_idle(now)
        held = self.publication.items[item]
        fenced = self._fenced(held)
        if fenced is not None:
            return fenced
        if generation != held.generation:
            return {"disposition": "SUPERSEDED", "generation": held.generation}
        if now >= held.ticket_expires_at:
            return {"disposition": "TICKET_EXPIRED", "generation": held.generation}
        held.offset = offset
        self.publication.touched_at = now
        return {"disposition": "RECEIVING", "offset": offset}

    def _complete(
        self, *, now: int, item: str, generation: int, matches: bool = True
    ) -> dict[str, Any]:
        """The completing PATCH: it stages, and never installs or asks approval."""
        self._expire_idle(now)
        held = self.publication.items[item]
        fenced = self._fenced(held)
        if fenced is not None:
            return fenced
        if held.state == "staged":
            return {"disposition": "STAGED"}
        if generation != held.generation:
            return {"disposition": "SUPERSEDED", "generation": held.generation}
        if now >= held.ticket_expires_at:
            return {"disposition": "TICKET_EXPIRED", "generation": held.generation}
        if not matches:
            return {"disposition": "DIGEST_MISMATCH"}
        held.state = "staged"
        self.publication.touched_at = now
        return {"disposition": "STAGED"}

    # ---- finalize, apply, cancel ----------------------------------------------------

    def _finalize(self, *, now: int, manifest: str) -> dict[str, Any]:
        self._expire_idle(now)
        record = self.publication
        if manifest != record.manifest:
            return {"error": "intent_conflict"}
        if record.state != "OPEN":
            return {"state": record.state, "joined": True}
        waiting = sum(1 for item in record.items.values() if item.state != "staged")
        if waiting:
            return {"error": "stages_incomplete", "unstaged": waiting}
        self._settled("SEALED", now)
        return {"state": "SEALED", "joined": False}

    def _claim(self, *, now: int) -> dict[str, Any]:
        """The apply worker (or operator plane) taking the fence; not a client operation."""
        record = self.publication
        if record.state != "SEALED" or record.fence is not None:
            return {"claimed": False, "state": record.state}
        self._settled("APPLYING", now)
        return {"claimed": True, "state": "APPLYING"}

    def _outcomes(
        self,
        *,
        now: int,
        items: dict[str, Any] | None = None,
        parents: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Settled item states (`state` or `[state, reason]`) and parent outcomes."""
        record = self.publication
        for name, outcome in (items or {}).items():
            state, reason = outcome if isinstance(outcome, list) else (outcome, None)
            record.items[name].state, record.items[name].reason = state, reason
        record.parents.update(parents or {})
        aggregate = settle(
            [(item.state, item.reason) for item in record.items.values()],
            record.parents.values(),
            fence=record.fence,
        )
        self._settled(aggregate.state, now)
        return {"state": aggregate.state, "terminal": aggregate.terminal}

    def _cancel(self, *, now: int) -> dict[str, Any]:
        self._expire_idle(now)
        record = self.publication
        if record.state in _TERMINAL:
            return {"disposition": record.state, "changed": False}
        if record.state in {"OPEN", "SEALED"}:
            record.fence = "cancelled"
            self._fence_items("cancelled")
            self._settled("CANCELLED", now)
            return {
                "disposition": "CANCELLED",
                "changed": True,
                "prior_stages": {name: item.prior_stage for name, item in record.items.items()},
            }
        changed = record.fence is None
        record.fence = "cancelled"
        # Undecided work is fenced now; claimed work settles through `_outcomes`.
        self._fence_items("cancelled")
        for item in record.items.values():
            if item.state == "pending_approval":
                item.state = "cancelled"
        return {
            "disposition": "CANCEL_REQUESTED",
            "reason": "APPLY_IN_FLIGHT",
            "changed": changed,
        }

    # ---- status --------------------------------------------------------------------

    def _status(
        self,
        *,
        now: int,
        page_size: int = 200,
        cursor: str | None = None,
        states: list[str] | None = None,
        creator: str | None = None,
    ) -> dict[str, Any]:
        record = self.publication
        if creator is not None and creator != self.current[0]:
            return {"error": "not_found"}
        if record.settled_at is not None and now - record.settled_at > RECEIPT_RETENTION_SECONDS:
            return {"error": "expired_intent"}
        start = 0
        if cursor is None:
            revision, pinned_at = record.revision, now
            record.snapshots[revision] = [
                *((name, outcome) for name, outcome in sorted(record.parents.items())),
                *((name, item.state) for name, item in sorted(record.items.items())),
            ]
        else:
            held = record.cursors.get(cursor)
            if held is None or held["states"] != states or held["page_size"] != page_size:
                return {"error": "invalid_cursor"}
            revision, pinned_at, start = held["revision"], held["pinned_at"], held["start"]
            terminal = revision == record.revision and record.state in _TERMINAL
            if not terminal and now - pinned_at > CURSOR_TTL_SECONDS:
                return {"error": "cursor_expired"}
        rows = [row for row in record.snapshots[revision] if states is None or row[1] in states]
        page = rows[start : start + page_size]
        following = None
        if start + page_size < len(rows):
            following = f"c{revision}.{start + page_size}.{len(record.cursors)}"
            record.cursors[following] = {
                "revision": revision,
                "pinned_at": pinned_at,
                "start": start + page_size,
                "states": states,
                "page_size": page_size,
            }
        return {
            "revision": revision,
            "rows": [name for name, _ in page],
            "states": [state for _, state in page],
            "next_cursor": following,
        }
