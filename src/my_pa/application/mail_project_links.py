"""WP-MPL: the mail project link pass.

Model-free and deterministic, and bounded in the SQL work it does, not only in
what it writes. One pass (`MailProjectLinkPass.run`):

1. reads the Projects' number tokens once
   (`domain.search.mail_project_links.project_tokens`);
2. walks the Principal's mail in message-id order from where the previous pass
   stopped (a cursor this object holds per Principal), one key range of at most
   `range_size` messages at a time, until `max_messages` messages are examined or
   the end of the mail is reached (`sweep_completed`, and the cursor starts over);
3. per range, in its own transaction: reads the range's messages and the other
   messages of their conversations (context for propagation only), the number
   hits, the title-rule link and the participant link of those messages only (the
   last two through the very expressions the Constraint signal consumers use),
   derives the range's links (`derive`), applies the difference against the stored
   rows of the deterministic methods whose message id falls in the range (so a
   vanished message's rows go too), and sets the range's mail chunks' `project_id`
   in place (nothing is re-embedded).

Each statement therefore reads one range and its conversations, never the whole
mailbox, and each range commits on its own: a pass stopped by a failure keeps the
ranges it finished and the next pass resumes at the failed range. A restarted
process starts a new sweep from the first message (the rows are derived, so this
only repeats work). A second sweep with nothing changed writes nothing.

The report is closed count names and integers, plus, on a failure, the failing
stage and a closed error code: the exception's class name (for a store failure,
the driver's error class), never its message.
"""

from __future__ import annotations

import re
from collections import Counter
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
    chunk_project,
    derive,
    project_tokens,
)

__all__ = [
    "DEFAULT_MAX_MESSAGES",
    "DEFAULT_RANGE_SIZE",
    "MailProjectLinkPass",
    "MailProjectLinkReport",
    "MailProjectLinkSettings",
    "MailProjectLinkStore",
    "derive_range",
    "error_code",
]

#: The most messages one pass examines (its work budget).
DEFAULT_MAX_MESSAGES: Final = 5000
#: The most messages one key range (one transaction) examines.
DEFAULT_RANGE_SIZE: Final = 500

_CODE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class MailProjectLinkStore(Protocol):
    """The slice of `infrastructure.persistence.mail_project_links` this pass uses."""

    def projects(self, principal_id: str) -> list[ProjectKeys]: ...

    def range_ids(self, principal_id: str, after: str | None, limit: int) -> list[str]: ...

    def range_messages(
        self, principal_id: str, message_ids: Sequence[str]
    ) -> list[MessageFact]: ...

    def number_hits(
        self, principal_id: str, tokens: Mapping[str, str], message_ids: Sequence[str]
    ) -> list[Hit]: ...

    def rule_hits(self, principal_id: str, message_ids: Sequence[str]) -> list[Hit]: ...

    def participant_hits(
        self, principal_id: str, as_of: datetime, message_ids: Sequence[str]
    ) -> list[Hit]: ...

    def stored(
        self,
        principal_id: str,
        methods: Collection[str],
        after: str | None = None,
        upto: str | None = None,
    ) -> dict[tuple[str, str, str], tuple[int, str, str]]: ...

    def insert(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int: ...

    def update(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int: ...

    def delete(self, principal_id: str, keys: Sequence[tuple[str, str, str]]) -> int: ...

    def set_chunk_projects(self, principal_id: str, wanted: Mapping[str, str | None]) -> int: ...

    def coverage(self, principal_id: str) -> dict[str, int]: ...


type Sessions = Callable[[], AbstractContextManager[MailProjectLinkStore]]


@dataclass(frozen=True, slots=True)
class MailProjectLinkSettings:
    """One pass's budget."""

    max_messages: int = DEFAULT_MAX_MESSAGES
    range_size: int = DEFAULT_RANGE_SIZE


@dataclass(frozen=True, slots=True)
class MailProjectLinkReport:
    """Closed count names and integers; on a failure, its stage and error class only."""

    counts: Mapping[str, int]
    stage: str | None = None
    error: str | None = None


def error_code(exc: BaseException) -> str:
    """A closed code for `exc`: its `code` attribute when it carries a safe one, else its
    class name. Never its message, which can quote a value."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _CODE.match(code):
        return code
    return type(exc).__name__


def derive_range(
    store: MailProjectLinkStore,
    principal_id: str,
    tokens: Mapping[str, str],
    message_ids: Sequence[str],
    now: datetime,
) -> Derivation:
    """The links of `message_ids` the rules derive now, with their conversations as context."""
    context = store.range_messages(principal_id, message_ids)
    every = [message.message_id for message in context]
    hits = [
        *store.number_hits(principal_id, tokens, every),
        *store.rule_hits(principal_id, every),
        *store.participant_hits(principal_id, now, message_ids),
    ]
    return derive(context, hits, scope=message_ids)


class MailProjectLinkPass:
    """One bounded, resumable link pass (module docstring)."""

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
        self._cursors: dict[str, str | None] = {}

    def run(self, principal_id: str) -> MailProjectLinkReport:
        now = self._clock()
        counts: Counter[str] = Counter()
        stage = "tokens"
        try:
            with self._sessions() as store:
                tokens, ambiguous_tokens = project_tokens(store.projects(principal_id))
            counts["tokens"] = len(tokens)
            counts["tokens_ambiguous"] = ambiguous_tokens
            stage = "range"
            while counts["messages_examined"] < self._settings.max_messages:
                limit = min(
                    self._settings.range_size,
                    self._settings.max_messages - counts["messages_examined"],
                )
                done = self._range(
                    store_sessions=self._sessions,
                    principal_id=principal_id,
                    tokens=tokens,
                    limit=limit,
                    now=now,
                    counts=counts,
                )
                if done:
                    counts["sweep_completed"] = 1
                    break
        except Exception as exc:
            failed = {key: value for key, value in counts.items() if value}
            failed["run_failed"] = 1
            return MailProjectLinkReport(counts=failed, stage=stage, error=error_code(exc))
        return MailProjectLinkReport(counts=dict(counts))

    def _range(
        self,
        *,
        store_sessions: Sessions,
        principal_id: str,
        tokens: Mapping[str, str],
        limit: int,
        now: datetime,
        counts: Counter[str],
    ) -> bool:
        """Process the next key range in one transaction; `True` when it reached the end."""
        after = self._cursors.get(principal_id)
        with store_sessions() as store:
            ids = store.range_ids(principal_id, after, limit)
            upto = ids[-1] if len(ids) == limit else None
            derived = derive_range(store, principal_id, tokens, ids, now)
            stored = store.stored(principal_id, DETERMINISTIC_METHODS, after=after, upto=upto)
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
            counts["inserted"] += store.insert(principal_id, inserts, RULES_VERSION, now)
            counts["updated"] += store.update(principal_id, updates, RULES_VERSION, now)
            counts["deleted"] += store.delete(principal_id, deletes)
            by_message: dict[str, list[Link]] = {message_id: [] for message_id in ids}
            for link in derived.links:
                by_message[link.message_id].append(link)
            counts["chunks_updated"] += store.set_chunk_projects(
                principal_id,
                {message_id: chunk_project(own) for message_id, own in by_message.items()},
            )
        # Committed: only now does the cursor move past the range.
        counts.update(dict(derived.counts))
        counts["messages_examined"] += len(ids)
        counts["ranges"] += 1
        self._cursors[principal_id] = upto
        return upto is None
