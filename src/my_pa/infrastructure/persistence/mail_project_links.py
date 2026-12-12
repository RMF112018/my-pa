"""WP-MPL: persistence for the mail project links (`knowledge.communication_project_links`).

`SqlMailProjectLinkStore` over one `Connection` (one transaction), partitioned per
call through `principal_scope`: reads through `principal_scoped`, joins and
correlated subqueries through `matching_partition_criterion`, updates and deletes
through `partition_criterion`, inserts through `principal_bound_values`.

**The rules' facts.** The title-rule link and the participant link are not written
again here: `rule_hits` and `participant_hits` compose the very expressions the
Constraint signal consumers use (`constraint_signals._linking_signals` and
`_participant_projects`), so this pass and those consumers cannot drift; a database
test pins the stored rule-derived subset to `constraint_signals.linked_messages`.
`number_hits` finds the Projects' number tokens with one global regular expression
per field (`domain.search.mail_project_links.token_pattern`) and returns only the
matched token, never text.

**Writes** touch only the rows of the methods the caller names (the deterministic
pass's own): a model-suggested method's rows are never read, rewritten or deleted
by it. The chunks' `project_id` is rewritten by the chunk repository
(`SqlChunkRepository.refresh_message_projects`), in place.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Final

from sqlalchemy import delete, func, insert, select, tuple_, update
from sqlalchemy.engine import Connection

from my_pa.domain.search.mail_project_links import (
    Hit,
    Link,
    LinkMethod,
    MessageFact,
    ProjectKeys,
    evidence_for_token,
    token_pattern,
)
from my_pa.infrastructure.persistence.constraint_signals import (
    _linking_signals,
    _participant_projects,
    semantic_self_addresses,
)
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    communication_project_links,
    projects,
)

__all__ = ["SqlMailProjectLinkStore", "StoredLink"]

links = communication_project_links
messages = communication_messages

#: Rows per write statement.
_BATCH: Final = 500

#: One stored row's mutable part: (tier, evidence, rules version).
type StoredLink = tuple[int, str, str]


def _batches[T](values: Sequence[T]) -> list[Sequence[T]]:
    return [values[start : start + _BATCH] for start in range(0, len(values), _BATCH)]


class SqlMailProjectLinkStore:
    """The link table and the facts its rules read, over one `Connection`."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    # --- the facts -----------------------------------------------------------------

    def projects(self, principal_id: str) -> list[ProjectKeys]:
        """Every Project's number and aliases (any state: a number is evidence)."""
        rows = self._connection.execute(
            principal_scoped(
                select(projects.c.project_id, projects.c.project_number, projects.c.aliases),
                projects,
                capture_context(principal_id),
            ).order_by(projects.c.project_id)
        ).all()
        return [
            ProjectKeys(
                project_id=row.project_id,
                project_number=row.project_number,
                aliases=tuple(alias for alias in row.aliases or () if isinstance(alias, str)),
            )
            for row in rows
        ]

    def messages(self, principal_id: str) -> list[MessageFact]:
        """Every message of the Principal: its id and conversation, no text."""
        rows = self._connection.execute(
            principal_scoped(
                select(messages.c.message_id, messages.c.conversation_id),
                messages,
                capture_context(principal_id),
            ).order_by(messages.c.message_id)
        ).all()
        return [MessageFact(row.message_id, row.conversation_id) for row in rows]

    def number_hits(self, principal_id: str, tokens: Mapping[str, str]) -> list[Hit]:
        """Messages whose subject or stored text holds a number token, per field.

        `tokens` maps a lower-cased token to its Project. One global,
        case-insensitive match per field over the Principal's mail; only the matched
        token comes back (as its evidence hash), never text.
        """
        if not tokens:
            return []
        pattern = token_pattern(tokens)
        context = capture_context(principal_id)
        hits: list[Hit] = []
        fields = (
            (messages.c.subject, LinkMethod.NUMBER_SUBJECT),
            (messages.c.search_text, LinkMethod.NUMBER_BODY),
        )
        for column, method in fields:
            matched = func.regexp_matches(column, pattern, "gi")
            rows = self._connection.execute(
                principal_scoped(
                    select(messages.c.message_id, matched.label("hit")),
                    messages,
                    context,
                ).where(column.is_not(None))
            ).all()
            for row in rows:
                token = str(row.hit[0]).lower()
                project_id = tokens.get(token)
                if project_id is not None:
                    hits.append(Hit(row.message_id, project_id, method, evidence_for_token(token)))
        return hits

    def rule_hits(self, principal_id: str) -> list[Hit]:
        """The title-rule link, exactly as the Constraint signal consumers read it."""
        joined, signal, linking = _linking_signals(messages)
        rows = self._connection.execute(
            principal_scoped(
                select(messages.c.message_id, signal.c.project_id, signal.c.signal_id).select_from(
                    messages.join(joined, linking)
                ),
                messages,
                capture_context(principal_id),
            )
        ).all()
        return [
            Hit(row.message_id, row.project_id, LinkMethod.TITLE_RULE, f"sig:{row.signal_id}")
            for row in rows
        ]

    def participant_hits(self, principal_id: str, as_of: datetime) -> list[Hit]:
        """The participant link, exactly as the Constraint signal consumers read it.

        The owner's own addresses (`semantic_self_addresses`) never link.
        """
        exclude = semantic_self_addresses(self._connection, principal_id)
        joined, project, linking = _participant_projects(messages, exclude, as_of)
        participation = joined.c.linking_participation_participation_id
        rows = self._connection.execute(
            principal_scoped(
                select(
                    messages.c.message_id,
                    project.label("project_id"),
                    participation.label("participation_id"),
                ).select_from(messages.join(joined, linking)),
                messages,
                capture_context(principal_id),
            )
        ).all()
        return [
            Hit(
                row.message_id,
                row.project_id,
                LinkMethod.PARTICIPANT,
                f"ppt:{row.participation_id}",
            )
            for row in rows
        ]

    # --- the link table ------------------------------------------------------------

    def stored(
        self, principal_id: str, methods: Collection[str]
    ) -> dict[tuple[str, str, str], StoredLink]:
        """The stored rows of `methods`: (message, project, method) -> (tier, evidence, rules)."""
        rows = self._connection.execute(
            principal_scoped(
                select(
                    links.c.message_id,
                    links.c.project_id,
                    links.c.method,
                    links.c.tier,
                    links.c.evidence,
                    links.c.rules_version,
                ),
                links,
                capture_context(principal_id),
            ).where(links.c.method.in_(sorted(methods)))
        ).all()
        return {
            (row.message_id, row.project_id, row.method): (
                int(row.tier),
                row.evidence,
                row.rules_version,
            )
            for row in rows
        }

    def insert(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int:
        context = capture_context(principal_id)
        for batch in _batches(rows):
            self._connection.execute(
                insert(links),
                [
                    principal_bound_values(
                        {
                            "message_id": link.message_id,
                            "project_id": link.project_id,
                            "method": link.method,
                            "tier": link.tier,
                            "evidence": link.evidence,
                            "rules_version": rules_version,
                            "created_at": now,
                            "updated_at": now,
                        },
                        links,
                        context,
                    )
                    for link in batch
                ],
            )
        return len(rows)

    def update(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int:
        context = capture_context(principal_id)
        for link in rows:
            self._connection.execute(
                update(links)
                .where(
                    partition_criterion(links, context),
                    links.c.message_id == link.message_id,
                    links.c.project_id == link.project_id,
                    links.c.method == link.method,
                )
                .values(
                    tier=link.tier,
                    evidence=link.evidence,
                    rules_version=rules_version,
                    updated_at=now,
                )
            )
        return len(rows)

    def delete(self, principal_id: str, keys: Sequence[tuple[str, str, str]]) -> int:
        context = capture_context(principal_id)
        removed = 0
        for batch in _batches(keys):
            removed += self._connection.execute(
                delete(links).where(
                    partition_criterion(links, context),
                    tuple_(links.c.message_id, links.c.project_id, links.c.method).in_(list(batch)),
                )
            ).rowcount
        return removed

    def refresh_chunks(self, principal_id: str, limit: int) -> tuple[int, int]:
        """Rewrite mail chunks' Project in place (`SqlChunkRepository`), at most `limit`."""
        return SqlChunkRepository(self._connection).refresh_message_projects(principal_id, limit)

    # --- coverage ------------------------------------------------------------------

    def coverage(self, principal_id: str) -> dict[str, int]:
        """Counts only: stored rows per method, linked messages, indexed mail and chunks."""
        context = capture_context(principal_id)
        per_method = Counter(
            {
                row.method: int(row.rows)
                for row in self._connection.execute(
                    principal_scoped(
                        select(links.c.method, func.count().label("rows")).group_by(links.c.method),
                        links,
                        context,
                    )
                ).all()
            }
        )
        linked = self._connection.execute(
            principal_scoped(select(func.count(func.distinct(links.c.message_id))), links, context)
        ).scalar_one()
        indexed, with_project = SqlChunkRepository(self._connection).message_project_coverage(
            principal_id
        )
        counts = {f"rows_{method}": count for method, count in sorted(per_method.items())}
        counts.update(
            {
                "rows": sum(per_method.values()),
                "messages_with_rows": int(linked),
                "indexed_messages": indexed,
                "chunks_with_project": with_project,
            }
        )
        return counts
