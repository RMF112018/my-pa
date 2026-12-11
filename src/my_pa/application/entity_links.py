"""WP-ELR-1/1b: the entity link pass over the shared vector index's sources.

Model-free and deterministic. One pass (`EntityLinkPass.run`):

1. reads the entity directory and builds it under the exact rules
   (`domain.search.entity_links.EntityDirectory`), with one digest per
   directory scope; a kind's sources are re-resolved only when the digest of the
   scope its resolver reads (email keys or person names) moves;
2. lists the indexed sources of the linked kinds whose links are missing or whose
   link version or scope digest moved, at most `max_sources`: never-linked sources
   first, then those whose input moved, then digest-only refreshes, newest first
   within each;
3. for each, while `max_seconds` lasts, reads its input through its kind's
   registered loader (prefetched `LOAD_BATCH` sources at a time in one read-only
   transaction, `EntityLinkStore.load_many`; if that batch read fails, each of its
   sources is read on its own), resolves it through its kind's registered rules
   (`domain.search.entity_links.RESOLVERS`, unioned) and
   replaces its links and state in one transaction (one source's failure is
   counted, `source_failed`, and the pass goes on); a source the time budget did
   not reach is `deferred` to the next pass;
4. sweeps the links of vanished sources and of entities no longer active.

`directory_changed` (WP-ELR-2b) counts the sources seen only because their kind's
scope digest moved (a directory key was bound, edited or retired; the source's own
input did not move), so a directory-driven refresh backlog is visible in the log.

It writes only `source_entity_links` and `source_entity_link_states`: never an
entity, an attendee or any identity row. Its report is closed count names and
integers only, never an address, a name or a source id. A second pass with
nothing changed lists nothing and writes nothing.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from my_pa.domain.common.time import utc_now
from my_pa.domain.search.entity_links import (
    LINK_COUNTS,
    LINKED_KINDS,
    DirectoryEntry,
    EntityDirectory,
    KindCoverage,
    Link,
    Resolution,
    SourceInput,
    StaleSource,
    resolve,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind

__all__ = [
    "DEFAULT_CROWDED_PERSONS",
    "DEFAULT_MAX_SECONDS",
    "DEFAULT_MAX_SOURCES",
    "LOAD_BATCH",
    "REPORT_COUNTS",
    "EntityLinkPass",
    "EntityLinkReport",
    "EntityLinkSettings",
    "EntityLinkStore",
    "coverage_payload",
    "outcome_payload",
]

#: The most sources one pass resolves.
DEFAULT_MAX_SOURCES: Final = 2000
DEFAULT_CROWDED_PERSONS: Final = 2
#: The longest one pass resolves sources, in seconds (the sweep runs after it).
DEFAULT_MAX_SECONDS: Final = 120

#: Sources whose input one prefetch reads together.
LOAD_BATCH: Final = 200

#: Every count a report may carry: the design's names plus the failure and budget ones.
REPORT_COUNTS: Final = (*LINK_COUNTS, "deferred", "lookup_failed", "source_failed", "sweep_failed")


class EntityLinkStore(Protocol):
    """The slice of `infrastructure.persistence.entity_links` this pass uses."""

    def directory(self, principal_id: str) -> list[DirectoryEntry]: ...

    def crowded_organizations(self, principal_id: str, minimum: int) -> frozenset[str]: ...

    def stale_sources(
        self, principal_id: str, digests: Mapping[SemanticSourceKind, str], limit: int
    ) -> list[StaleSource]: ...

    def load(self, principal_id: str, source: StaleSource) -> SourceInput: ...

    def load_many(self, principal_id: str, sources: Sequence[StaleSource]) -> list[SourceInput]: ...

    def replace(
        self,
        principal_id: str,
        source: StaleSource,
        digest: str,
        wanted: Sequence[Link],
        now: datetime,
    ) -> tuple[int, int]: ...

    def sweep(self, principal_id: str) -> int: ...

    def coverage(self, principal_id: str) -> list[KindCoverage]: ...


type Sessions = Callable[[], AbstractContextManager[EntityLinkStore]]


@dataclass(frozen=True, slots=True)
class EntityLinkSettings:
    """One pass's budget."""

    max_sources: int = DEFAULT_MAX_SOURCES
    max_seconds: float = float(DEFAULT_MAX_SECONDS)
    #: Entities no text mention links to (`MY_PA_ENTITY_LINKS_MENTION_EXCLUDE`).
    mention_exclude: frozenset[str] = frozenset()
    #: An organization with this many affiliated persons is never mentioned (0: off).
    crowded_organization_persons: int = DEFAULT_CROWDED_PERSONS


@dataclass(frozen=True, slots=True)
class EntityLinkReport:
    """Closed count names and integers only."""

    counts: Mapping[str, int]


class EntityLinkPass:
    """One bounded, idempotent link pass (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        settings: EntityLinkSettings,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._settings = settings
        self._clock = clock
        self._monotonic = monotonic

    def run(self, principal_id: str) -> EntityLinkReport:
        started = self._monotonic()
        counts: Counter[str] = Counter(dict.fromkeys(LINK_COUNTS, 0))
        try:
            with self._sessions() as store:
                now = self._clock()
                excluded = self._settings.mention_exclude
                minimum = self._settings.crowded_organization_persons
                if minimum > 0:
                    excluded = excluded | store.crowded_organizations(principal_id, minimum)
                directory = EntityDirectory.build(store.directory(principal_id), now, excluded)
                digests = {kind: directory.digest_for(kind) for kind in LINKED_KINDS}
                stale = store.stale_sources(principal_id, digests, self._settings.max_sources)
        except Exception:
            counts["lookup_failed"] += 1
            return EntityLinkReport(dict(sorted(counts.items())))
        inputs: dict[int, SourceInput] = {}
        for position, source in enumerate(stale):
            if self._monotonic() - started >= self._settings.max_seconds:
                counts["deferred"] += len(stale) - position
                break
            if position % LOAD_BATCH == 0:
                inputs = self._prefetch(principal_id, stale, position)
            counts["sources_seen"] += 1
            counts["directory_changed"] += 1 if source.directory_changed else 0
            try:
                with self._sessions() as store:
                    loaded = inputs.get(position)
                    if loaded is None:
                        loaded = store.load(principal_id, source)
                    resolution = resolve(loaded, directory)
                    written, removed = store.replace(
                        principal_id, source, digests[source.kind], resolution.links, now
                    )
            except Exception:
                counts["source_failed"] += 1
                continue
            counts.update(resolution.counts)
            counts["sources_linked"] += 1 if resolution.links else 0
            counts["links_written"] += written
            counts["links_removed"] += removed
        try:
            with self._sessions() as store:
                counts["links_removed"] += store.sweep(principal_id)
        except Exception:
            counts["sweep_failed"] += 1
        return EntityLinkReport(dict(sorted(counts.items())))

    def _prefetch(
        self, principal_id: str, stale: Sequence[StaleSource], start: int
    ) -> dict[int, SourceInput]:
        """The inputs of `stale[start : start + LOAD_BATCH]` by position, or none when
        the batch read fails (each source is then read on its own)."""
        batch = stale[start : start + LOAD_BATCH]
        try:
            with self._sessions() as store:
                loaded = store.load_many(principal_id, batch)
        except Exception:
            return {}
        if len(loaded) != len(batch):
            return {}
        return {start + offset: value for offset, value in enumerate(loaded)}


def outcome_payload(
    kind: str, resolutions: Iterable[Resolution], *, top: int = 10
) -> dict[str, object]:
    """Counts only, for one kind's dry run: sources resolved, links per role, the
    closed outcome counts, and the `top` most frequent unlinked outcomes by key
    pseudonym (`(outcome, key digest)` with the number of sources showing it)."""
    sampled = 0
    linked = 0
    roles: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    misses: Counter[tuple[str, str]] = Counter()
    for resolution in resolutions:
        sampled += 1
        linked += 1 if resolution.links else 0
        roles.update(link.role.value for link in resolution.links)
        counts.update(resolution.counts)
        misses.update(set(resolution.misses))
    return {
        "source_kind": kind,
        "sampled": sampled,
        "linked_sources": linked,
        "links_by_role": dict(sorted(roles.items())),
        "outcomes": dict(sorted(counts.items())),
        "top_unlinked": [
            {"outcome": outcome, "key": key, "sources": number}
            for (outcome, key), number in sorted(
                misses.items(), key=lambda item: (-item[1], item[0])
            )[:top]
        ],
    }


def coverage_payload(rows: Sequence[KindCoverage]) -> list[dict[str, object]]:
    """Counts only, per kind: sources, linked sources, distinct entities and the share."""
    return [
        {
            "source_kind": row.kind,
            "sources": row.sources,
            "linked_sources": row.linked_sources,
            "entities": row.entities,
            "share": round(row.linked_sources / row.sources, 4) if row.sources else 0.0,
            "roles": {
                role: {"links": links, "entities": entities} for role, links, entities in row.roles
            },
        }
        for row in rows
    ]
