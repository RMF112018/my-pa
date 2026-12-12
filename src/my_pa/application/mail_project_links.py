"""WP-MPL: the mail project link pass.

Model-free and deterministic. One pass (`MailProjectLinkPass.run`), in one
transaction:

1. reads the facts: every message's id and conversation, the Projects' number
   tokens (`domain.search.mail_project_links.project_tokens`), the number hits in
   subjects and stored text, the title-rule link and the participant link (the
   last two through the very expressions the Constraint signal consumers use);
2. derives every link (`domain.search.mail_project_links.derive`), conversation
   propagation included;
3. compares them with the stored rows of the deterministic methods only and
   applies the difference -- inserts, then updates, then deletes -- at most
   `max_writes` row changes in total (in key order), the rest `deferred` to the
   next pass;
4. rewrites, in place, the `project_id` of at most `max_writes` indexed mail
   messages' chunks whose stored value disagrees with their links' rule
   (`chunks_updated`, `chunks_deferred`): nothing is re-embedded.

A second pass with nothing changed writes nothing. Its report is closed count
names and integers only, never a subject, an address, a token or an id. A store
failure is one closed count (`run_failed`), and the transaction rolls back whole.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from my_pa.domain.common.time import utc_now
from my_pa.domain.search.mail_project_links import (
    DETERMINISTIC_METHODS,
    RULES_VERSION,
    Derivation,
    Hit,
    Link,
    MessageFact,
    ProjectKeys,
    derive,
    project_tokens,
)

__all__ = [
    "DEFAULT_MAX_WRITES",
    "MailProjectLinkPass",
    "MailProjectLinkReport",
    "MailProjectLinkSettings",
    "MailProjectLinkStore",
    "derive_now",
]

#: The most link-row changes (and, separately, chunk messages) one pass writes.
DEFAULT_MAX_WRITES: Final = 20_000


class MailProjectLinkStore(Protocol):
    """The slice of `infrastructure.persistence.mail_project_links` this pass uses."""

    def projects(self, principal_id: str) -> list[ProjectKeys]: ...

    def messages(self, principal_id: str) -> list[MessageFact]: ...

    def number_hits(self, principal_id: str, tokens: Mapping[str, str]) -> list[Hit]: ...

    def rule_hits(self, principal_id: str) -> list[Hit]: ...

    def participant_hits(self, principal_id: str, as_of: datetime) -> list[Hit]: ...

    def stored(
        self, principal_id: str, methods: Collection[str]
    ) -> dict[tuple[str, str, str], tuple[int, str, str]]: ...

    def insert(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int: ...

    def update(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int: ...

    def delete(self, principal_id: str, keys: Sequence[tuple[str, str, str]]) -> int: ...

    def refresh_chunks(self, principal_id: str, limit: int) -> tuple[int, int]: ...

    def coverage(self, principal_id: str) -> dict[str, int]: ...


type Sessions = Callable[[], AbstractContextManager[MailProjectLinkStore]]


@dataclass(frozen=True, slots=True)
class MailProjectLinkSettings:
    """One pass's budget."""

    max_writes: int = DEFAULT_MAX_WRITES


@dataclass(frozen=True, slots=True)
class MailProjectLinkReport:
    """Closed count names and integers only."""

    counts: Mapping[str, int]


def derive_now(store: MailProjectLinkStore, principal_id: str, now: datetime) -> Derivation:
    """Every link the rules derive now, with the token counts (reads only)."""
    tokens, ambiguous_tokens = project_tokens(store.projects(principal_id))
    hits = [
        *store.number_hits(principal_id, tokens),
        *store.rule_hits(principal_id),
        *store.participant_hits(principal_id, now),
    ]
    derived = derive(store.messages(principal_id), hits)
    counts = dict(derived.counts)
    counts["tokens"] = len(tokens)
    counts["tokens_ambiguous"] = ambiguous_tokens
    return Derivation(links=derived.links, counts=counts)


class MailProjectLinkPass:
    """One bounded, idempotent link pass (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        settings: MailProjectLinkSettings | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._sessions = sessions
        self._settings = settings or MailProjectLinkSettings()
        self._clock = clock

    def run(self, principal_id: str) -> MailProjectLinkReport:
        now = self._clock()
        budget = self._settings.max_writes
        try:
            with self._sessions() as store:
                derived = derive_now(store, principal_id, now)
                counts = dict(derived.counts)
                stored = store.stored(principal_id, DETERMINISTIC_METHODS)
                wanted = {
                    (link.message_id, link.project_id, link.method): link for link in derived.links
                }
                inserts = [wanted[key] for key in sorted(wanted.keys() - stored.keys())]
                updates = [
                    wanted[key]
                    for key in sorted(wanted.keys() & stored.keys())
                    if stored[key] != (wanted[key].tier, wanted[key].evidence, RULES_VERSION)
                ]
                deletes = sorted(stored.keys() - wanted.keys())
                pending = len(inserts) + len(updates) + len(deletes)
                inserts = inserts[:budget]
                updates = updates[: budget - len(inserts)]
                deletes = deletes[: budget - len(inserts) - len(updates)]
                counts["inserted"] = store.insert(principal_id, inserts, RULES_VERSION, now)
                counts["updated"] = store.update(principal_id, updates, RULES_VERSION, now)
                counts["deleted"] = store.delete(principal_id, deletes)
                counts["deferred"] = pending - len(inserts) - len(updates) - len(deletes)
                refreshed, more = store.refresh_chunks(principal_id, budget)
                counts["chunks_updated"] = refreshed
                counts["chunks_deferred"] = more
        except Exception:
            return MailProjectLinkReport(counts={"run_failed": 1})
        return MailProjectLinkReport(counts=counts)
