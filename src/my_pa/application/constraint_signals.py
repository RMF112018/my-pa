"""The constraint signals sweep: flag new mail and meeting notes for Constraints (WP-CSIG).

One bounded, idempotent step the cycle worker runs after its communications poll.
It reads the Principal's still-open Constraints, then the mail and current
meeting-note versions it has not read under the current rule version (or whose
text changed), scores each with `domain.project_controls.signals`, and writes the
signals and a scan record in one transaction, so a failed pass rolls back whole
and the next pass repeats it.

**Reconciliation.** Rescanning an item (new text, or a new rule version) removes the
item's undecided signals the scan no longer produces; a decided one is never touched.
A message that names many Constraints on title alone is a digest and is flagged for none
(`signals.without_digest_noise`).

**What it never does.** It changes no Constraint, writes no evidence link and
decides nothing: a signal is a pointer for a person to confirm or dismiss. It
never rewrites a signal that has been decided (the repository's upsert only
touches a `new` row), which is what makes a dismissal permanent. It stores no
mail or note text, only identifiers, a score and closed reason codes.

**Project attribution.** A `match` carries its Constraint's Project. A
`candidate` (an item that reads like an unrecorded Constraint) is recorded only
where a Project is known: a meeting's own, or a conversation that already
matched a Constraint of that Project. Mail with no Project signal is never
flagged as a candidate.

Counts are closed names and integers; nothing here logs.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Protocol, cast

from my_pa.domain.common.time import utc_now
from my_pa.domain.project_controls.signals import (
    CANDIDATE_SCORE,
    RULE_VERSION,
    ConstraintFacts,
    ConstraintProfile,
    ItemKind,
    SignalHit,
    apply_thread_carry,
    build_profiles,
    reads_like_a_constraint,
    score_item,
    without_digest_noise,
)

__all__ = ["SWEEP_LIMIT", "WINDOW_DAYS", "ConstraintSignalSweep", "SignalSweepReport"]

#: At most this many mail messages and, separately, this many note versions per run.
SWEEP_LIMIT: Final = 300
#: Only items this recent are read; an older one is never flagged.
WINDOW_DAYS: Final = 45


class _MessageRow(Protocol):
    """A mail message the sweep has not read: what it needs of the stored row."""

    message_id: str
    conversation_id: str | None
    subject: str | None
    search_text: str | None
    digest: str
    message_time: datetime


class _NoteRow(Protocol):
    """A meeting-note version the sweep has not read."""

    note_version_id: str
    title: str
    project_id: str | None
    content_markdown: str
    digest: str
    recorded_at: datetime


class _SignalRepository(Protocol):
    """The slice of `SqlConstraintManagementRepository` the sweep uses."""

    def signal_open_constraints(self, principal_id: str) -> dict[str, list[ConstraintFacts]]: ...

    def signal_unscanned_messages(
        self, principal_id: str, *, rule_version: str, since: datetime, limit: int
    ) -> Sequence[_MessageRow]: ...

    def signal_unscanned_notes(
        self, principal_id: str, *, rule_version: str, since: datetime, limit: int
    ) -> Sequence[_NoteRow]: ...

    def signal_thread_scores(
        self, principal_id: str, conversation_id: str, *, exclude_ref: str
    ) -> dict[str, tuple[str, int]]: ...

    def signal_upsert(
        self,
        principal_id: str,
        *,
        project_id: str,
        item_kind: ItemKind,
        item_ref: str,
        item_time: datetime,
        hit: SignalHit | None,
        candidate_score: int | None,
        rule_version: str,
        at: datetime,
    ) -> str: ...

    def signal_retire_stale(
        self,
        principal_id: str,
        *,
        item_kind: ItemKind,
        item_ref: str,
        keep_constraint_ids: Sequence[str],
        keep_candidate_projects: Sequence[str],
    ) -> int: ...

    def signal_record_scan(
        self,
        principal_id: str,
        *,
        item_kind: ItemKind,
        item_ref: str,
        content_digest: str,
        rule_version: str,
        at: datetime,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _Item:
    """The item being flagged: what it is, its identifier and when it was written."""

    kind: ItemKind
    ref: str
    time: datetime


@dataclass(frozen=True, slots=True)
class SignalSweepReport:
    """What one run did, as closed count names (never an identifier or any text)."""

    rule_version: str
    counts: Mapping[str, int]


class ConstraintSignalSweep:
    """Reads unread items, scores them and records signals, in one transaction per run."""

    def __init__(
        self,
        *,
        unit_of_work: Callable[[], AbstractContextManager[Any]],
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._clock = clock

    def sweep(self, principal_id: str, *, limit: int = SWEEP_LIMIT) -> SignalSweepReport:
        counts: Counter[str] = Counter()
        at = self._clock()
        since = at - timedelta(days=WINDOW_DAYS)
        with self._unit_of_work() as work:
            repository = cast(_SignalRepository, work.constraints)
            facts = repository.signal_open_constraints(principal_id)
            profiles: dict[str, tuple[ConstraintProfile, ...]] = {
                project_id: build_profiles(constraints) for project_id, constraints in facts.items()
            }
            project_of = {
                constraint.constraint_id: project_id
                for project_id, constraints in facts.items()
                for constraint in constraints
            }
            if not profiles:
                counts["projects_without_open_constraints"] += 1
            for message in repository.signal_unscanned_messages(
                principal_id, rule_version=RULE_VERSION, since=since, limit=limit
            ):
                self._message(repository, principal_id, message, profiles, project_of, at, counts)
            for note in repository.signal_unscanned_notes(
                principal_id, rule_version=RULE_VERSION, since=since, limit=limit
            ):
                self._note(repository, principal_id, note, profiles, at, counts)
        return SignalSweepReport(rule_version=RULE_VERSION, counts=dict(sorted(counts.items())))

    def _message(
        self,
        repository: _SignalRepository,
        principal_id: str,
        row: _MessageRow,
        profiles: Mapping[str, tuple[ConstraintProfile, ...]],
        project_of: Mapping[str, str],
        at: datetime,
        counts: Counter[str],
    ) -> None:
        counts["messages_scanned"] += 1
        item = _Item(ItemKind.COMMUNICATION_MESSAGE, row.message_id, row.message_time)
        hits: list[SignalHit] = []
        for project_profiles in profiles.values():
            hits.extend(score_item(project_profiles, subject=row.subject, body=row.search_text))
        own, dropped = without_digest_noise(hits)
        if dropped:
            counts["digest_hits_dropped"] += dropped
            counts["digest_messages"] += 1
        thread: dict[str, tuple[str, int]] = {}
        if row.conversation_id is not None and not dropped:
            thread = repository.signal_thread_scores(
                principal_id, row.conversation_id, exclude_ref=row.message_id
            )
        carried = apply_thread_carry(
            own, {constraint_id: score for constraint_id, (_, score) in thread.items()}
        )
        kept: set[str] = set()
        for hit in sorted(carried, key=lambda h: (-h.score, h.constraint_id)):
            project_id = project_of.get(hit.constraint_id)
            if project_id is None:
                continue
            kept.add(hit.constraint_id)
            self._record(repository, principal_id, item, project_id, hit, None, at, counts)
        candidate_projects: set[str] = set()
        if not own and thread:
            candidate_projects = self._candidate_from_thread(
                repository, principal_id, row, item, thread, at, counts
            )
        self._retire(repository, principal_id, item, kept, candidate_projects, counts)
        repository.signal_record_scan(
            principal_id,
            item_kind=ItemKind.COMMUNICATION_MESSAGE,
            item_ref=row.message_id,
            content_digest=row.digest,
            rule_version=RULE_VERSION,
            at=at,
        )

    def _candidate_from_thread(
        self,
        repository: _SignalRepository,
        principal_id: str,
        row: _MessageRow,
        item: _Item,
        thread: Mapping[str, tuple[str, int]],
        at: datetime,
        counts: Counter[str],
    ) -> set[str]:
        """A silent-looking reply in a matched conversation that reads like a new blocker."""
        if not reads_like_a_constraint(row.subject, row.search_text):
            return set()
        projects = {project_id for project_id, _ in thread.values()}
        if len(projects) != 1:
            counts["candidates_skipped_ambiguous_project"] += 1
            return set()
        project_id = next(iter(projects))
        self._record(repository, principal_id, item, project_id, None, CANDIDATE_SCORE, at, counts)
        return {project_id}

    def _note(
        self,
        repository: _SignalRepository,
        principal_id: str,
        row: _NoteRow,
        profiles: Mapping[str, tuple[ConstraintProfile, ...]],
        at: datetime,
        counts: Counter[str],
    ) -> None:
        counts["notes_scanned"] += 1
        item = _Item(ItemKind.MEETING_NOTE_VERSION, row.note_version_id, row.recorded_at)
        scoped: dict[str, tuple[ConstraintProfile, ...]]
        if row.project_id is None:
            scoped = dict(profiles)
        else:
            scoped = (
                {row.project_id: profiles[row.project_id]} if row.project_id in profiles else {}
            )
        hits: list[tuple[str, SignalHit]] = []
        for project_id, project_profiles in scoped.items():
            hits.extend(
                (project_id, hit)
                for hit in score_item(
                    project_profiles, subject=row.title, body=row.content_markdown
                )
            )
        for project_id, hit in sorted(
            hits, key=lambda pair: (-pair[1].score, pair[1].constraint_id)
        ):
            self._record(repository, principal_id, item, project_id, hit, None, at, counts)
        candidate_projects: set[str] = set()
        if (
            not hits
            and row.project_id is not None
            and reads_like_a_constraint(row.title, row.content_markdown)
        ):
            self._record(
                repository, principal_id, item, row.project_id, None, CANDIDATE_SCORE, at, counts
            )
            candidate_projects = {row.project_id}
        self._retire(
            repository,
            principal_id,
            item,
            {hit.constraint_id for _, hit in hits},
            candidate_projects,
            counts,
        )
        repository.signal_record_scan(
            principal_id,
            item_kind=ItemKind.MEETING_NOTE_VERSION,
            item_ref=row.note_version_id,
            content_digest=row.digest,
            rule_version=RULE_VERSION,
            at=at,
        )

    @staticmethod
    def _retire(
        repository: _SignalRepository,
        principal_id: str,
        item: _Item,
        kept: set[str],
        candidate_projects: set[str],
        counts: Counter[str],
    ) -> None:
        """Remove the item's undecided signals this scan no longer produces."""
        removed = repository.signal_retire_stale(
            principal_id,
            item_kind=item.kind,
            item_ref=item.ref,
            keep_constraint_ids=sorted(kept),
            keep_candidate_projects=sorted(candidate_projects),
        )
        if removed:
            counts["signals_retired"] += removed

    @staticmethod
    def _record(
        repository: _SignalRepository,
        principal_id: str,
        item: _Item,
        project_id: str,
        hit: SignalHit | None,
        candidate_score: int | None,
        at: datetime,
        counts: Counter[str],
    ) -> None:
        outcome = repository.signal_upsert(
            principal_id,
            project_id=project_id,
            item_kind=item.kind,
            item_ref=item.ref,
            item_time=item.time,
            hit=hit,
            candidate_score=candidate_score,
            rule_version=RULE_VERSION,
            at=at,
        )
        kind = "candidates" if hit is None else "signals"
        counts[f"{kind}_{outcome}"] += 1
