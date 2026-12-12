"""The semantic constraint signals pass: mail the title rules cannot read (WP-LMR-3).

One bounded, resumable pass the cycles plane runs after each index pass of the
shared vector index. For each recent message that is indexed and linked to at
least one Project with open Constraints, it takes the message's *stored* vectors
(it never asks the model to vectorise a message again), ranks the open Constraints
of *all* its linked Projects together by cosine through the index's
`nearest_sources` (one read of those Projects' Constraint chunks per message,
every chunk of the message scored in memory), shows the `TOP_K` nearest to the
judge model in one request with the prompt `PROMPT_VERSION`, and records a
`semantic` signal for each Constraint the judge names that was among those shown.
A person reviews these in the same list, with the same confirm and dismiss, as the
title rules' signals.

**Project linkage, not a subject pattern.** A message is linked to a Project in
two ways, and its candidate Projects are the union of both, kept to Projects that
still have an open Constraint:

- *conversation*: it, or a message of its conversation, carries an undismissed
  title-rule `match` signal of the Project (the linkage the title rules establish,
  `persistence.constraint_signals.thread_scores`); the judge's own `semantic`
  signals never link;
- *participant*: a sender or recipient other than the owner is an Entity with a
  current participation in the Project (`entity_project_participations`: active
  row, active relationship, not ended). Without any known owner address the pass
  refuses to run (`skipped_no_self_addresses`) rather than link everything.

Participants are often on many Projects at once, so the participant list never
picks the Project: the nearest Constraints across every candidate do, and the
prompt names each Constraint's Project and says mail about a different Project is
not relevant. Two guards keep participant-only mail from spending the judge:
more candidate Projects than `max_projects` is skipped (`too_many_projects`), and
no shown Constraint at or above `min_score` is skipped (`no_close_constraint`).
Neither applies once a conversation link exists, and a skipped message is read
again when one appears. Unlinked mail, and linked mail none of whose Projects'
open Constraints is indexed yet (`no_candidates`), is not read and not marked, so
it is picked up as soon as a link or the index catches up. Calendar protocol mail
and the owner's own digests are never judged (`skip_reason`).

**One pair, one row.** A semantic signal shares the item-and-Constraint row with
the title rules: a pair they already flagged, or one already confirmed or
dismissed, is left untouched (a dismissal stays permanent), and title evidence for
a pair takes over an undecided semantic row (and forgets the message's semantic
scan, so the judge reads it again and restores its signal if the title rules
later let the pair go).

**Budget and the sleeping Mac.** A pass judges at most `max_messages` messages and
runs at most `max_seconds`. An unreachable model ends the pass quietly
(`skipped_unavailable` before it starts, `model_unavailable` mid-pass, when a
failed call is followed by a failed fresh probe) and the message being judged is
not marked, so the next pass judges it. A failed call while the probe still
answers (a 500, a timeout) is counted (`judge_call_failed`) and treated as an
unreadable answer. An unreadable
answer is counted (`judge_bad_output`) and recorded, and the message is judged
again on a later pass up to `MAX_BAD_OUTPUT_ATTEMPTS` times. A message is marked
only after a usable answer or a deterministic skip, and its writes are one
transaction, so a pass can stop anywhere and the next one resumes.

Counts are closed names and integers; nothing here logs, and no text is stored.
"""

from __future__ import annotations

import math
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.application.constraint_signals import WINDOW_DAYS
from my_pa.application.local_model_execution import (
    CurrentReviewSource,
    LocalReviewEffects,
    LocalReviewRequest,
    execute_local_review,
)
from my_pa.contracts.local_model import (
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.domain.common.identifiers import IdKind, validate_identifier
from my_pa.domain.common.time import utc_now
from my_pa.domain.identity.principal import Principal
from my_pa.domain.modeling.local_model_evidence import AuthorizedEvidenceUnit, EvidenceUnitIdentity
from my_pa.domain.modeling.local_model_policy import (
    Authority,
    RoutePolicy,
    SourceKind,
    SourceScope,
    Trigger,
)
from my_pa.domain.project_controls.semantic_signals import (
    JUDGE_TASK,
    MAX_BAD_OUTPUT_ATTEMPTS,
    MAX_PROMPT_CHARS,
    PROMPT_VERSION,
    SEMANTIC_RULE_VERSION,
    SEMANTIC_SCORE,
    TOP_K,
    JudgeCandidate,
    ProjectLabel,
    ScanOutcome,
    SkipReason,
    distinct_labels,
    first_line,
    judge_system_prompt,
    judge_user_prompt,
    relevant_labels,
    skip_reason,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind

__all__ = [
    "DEFAULT_MAX_PROJECTS",
    "DEFAULT_MIN_SCORE",
    "ConstraintReviewBinding",
    "ConstraintReviewPlan",
    "ConstraintReviewSeed",
    "SemanticSignalBudget",
    "SemanticSignalReport",
    "SemanticSignalSweep",
]

#: The default cap on a participant-only message's candidate Projects.
DEFAULT_MAX_PROJECTS: Final = 8
#: The default least cosine a participant-only message's nearest Constraint needs.
DEFAULT_MIN_SCORE: Final = 0.30
_SHA256: Final = re.compile(r"[0-9a-f]{64}")


class _Candidate(Protocol):
    """A message the pass may judge: what it needs of the candidate row."""

    @property
    def message_id(self) -> str: ...

    @property
    def subject(self) -> str | None: ...

    @property
    def digest(self) -> str: ...

    @property
    def message_time(self) -> datetime: ...


class _Hit(Protocol):
    """One scored source: the Constraint and its best cosine over the message's chunks."""

    @property
    def source_id(self) -> str: ...

    @property
    def score(self) -> float: ...


class _SignalStore(Protocol):
    """The slice of `persistence.constraint_signals.SqlSemanticSignalStore` used."""

    def candidates(
        self,
        principal_id: str,
        *,
        since: datetime,
        model: str,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        max_bad_outputs: int,
        limit: int,
        as_of: datetime,
        exclude_addresses: Sequence[str],
    ) -> Sequence[_Candidate]: ...

    def linked_projects(self, principal_id: str, message_id: str) -> list[str]: ...

    def participant_projects(
        self,
        principal_id: str,
        message_id: str,
        *,
        as_of: datetime,
        exclude_addresses: Sequence[str],
    ) -> list[str]: ...

    def self_addresses(self, principal_id: str) -> tuple[str, ...]: ...

    def message_text(
        self, principal_id: str, message_id: str
    ) -> tuple[str | None, str | None] | None: ...

    def open_constraints(self, principal_id: str) -> dict[str, list[dict[str, str | None]]]: ...

    def project_labels(self, principal_id: str) -> dict[str, tuple[str, str | None]]: ...

    def upsert(
        self,
        principal_id: str,
        *,
        project_id: str,
        constraint_id: str,
        item_ref: str,
        item_time: datetime,
        score: int,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        at: datetime,
    ) -> str: ...

    def retire_stale(
        self, principal_id: str, *, item_ref: str, keep_constraint_ids: Sequence[str]
    ) -> int: ...

    def retire_expired(
        self,
        principal_id: str,
        *,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        before: datetime,
    ) -> int: ...

    def record_scan(
        self,
        principal_id: str,
        *,
        message_id: str,
        content_digest: str,
        rule_version: str,
        prompt_version: str,
        judge_model: str,
        outcome: str,
        at: datetime,
    ) -> None: ...


class _Index(Protocol):
    """The slice of `persistence.embedding_chunks.SqlChunkRepository` used."""

    def source_vectors(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_id: str,
        source_version: str,
        *,
        model: str,
    ) -> list[tuple[float, ...]]: ...

    def nearest_sources(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        project_ids: Sequence[str],
    ) -> Sequence[_Hit]: ...


class SemanticSession(Protocol):
    """One transaction: the signal store and the index over the same connection."""

    @property
    def signals(self) -> _SignalStore: ...

    @property
    def index(self) -> _Index: ...


@dataclass(frozen=True, slots=True)
class SemanticSignalBudget:
    """How much one pass may do: messages judged and wall-clock seconds."""

    max_messages: int = 60
    max_seconds: float = 240.0

    def __post_init__(self) -> None:
        if self.max_messages < 1 or self.max_seconds <= 0:
            raise ValueError("a semantic signal budget is positive")


@dataclass(frozen=True, slots=True)
class SemanticSignalReport:
    """What one pass did, as closed count names (never an identifier or any text)."""

    rule_version: str
    prompt_version: str
    model: str
    counts: Mapping[str, int]


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintReviewSeed:
    """The directly linked message and candidate identities from the completed scan."""

    principal_id: str
    project_id: str
    message_id: str
    scan_digest: str
    constraint_id: str

    def matches_principal(self, principal_id: str) -> bool:
        """Check the seed's partition against the current sweep or grant."""
        return self.principal_id == principal_id


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintReviewBinding:
    """Owner-verified pair; the scan digest is separate from exact unit content hashes."""

    seed: ConstraintReviewSeed
    message: EvidenceUnitIdentity
    constraint: EvidenceUnitIdentity


@dataclass(frozen=True, slots=True, repr=False)
class ConstraintReviewPlan:
    """Owner authorization and effects for one material relevance pair.

    The resolver confirms this current project linkage, original scan digest,
    current open constraint, materiality and exact owner-authorized source
    versions, hashes and locators. The binding reader refreshes the same facts
    before and after each owner read. The effects independently fence payload
    rights, broker admission and advisory receipt settlement.
    """

    binding: ConstraintReviewBinding
    request: LocalReviewRequest
    policy: RoutePolicy
    effects: LocalReviewEffects
    read_current_binding: Callable[[], ConstraintReviewBinding | None] = field(repr=False)


class _PassEnded(Exception):  # noqa: N818 - control flow, never raised out of the pass
    """The model went away mid-pass: stop, mark nothing more."""


@dataclass(slots=True)
class _Judged:
    """What judging one message produced: kept Constraints and their Projects."""

    keep: dict[str, str]
    bad_output: bool = False


@dataclass(frozen=True, slots=True)
class _Shown:
    """One Constraint shown to the judge: its Project and its best cosine."""

    candidate: JudgeCandidate
    project: str
    score: float


@dataclass(frozen=True, slots=True)
class _Pass:
    """What every message of one pass shares."""

    constraints: Mapping[str, list[dict[str, str | None]]]
    labels: Mapping[str, tuple[str, str | None]]
    self_addresses: tuple[str, ...]
    at: datetime


class SemanticSignalSweep:
    """Judges linked, indexed mail against its Projects' nearest open Constraints."""

    def __init__(
        self,
        *,
        session: Callable[[], AbstractContextManager[SemanticSession]],
        model: LocalModelPort,
        embed_model: str,
        judge_model: str,
        budget: SemanticSignalBudget | None = None,
        max_projects: int = DEFAULT_MAX_PROJECTS,
        min_score: float = DEFAULT_MIN_SCORE,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        resolve_constraint_review: Callable[
            [ConstraintReviewSeed, float], ConstraintReviewPlan | None
        ]
        | None = None,
    ) -> None:
        if max_projects < 1 or not 0.0 <= min_score <= 1.0:
            raise ValueError("a project cap is positive and a minimum score is in 0..1")
        self._max_projects = max_projects
        self._min_score = min_score
        self._session = session
        self._model = model
        self._embed_model = embed_model
        self._judge_model = judge_model
        self._budget = budget or SemanticSignalBudget()
        self._clock = clock
        self._monotonic = monotonic
        self._resolve_constraint_review = resolve_constraint_review

    def sweep(self, principal_id: str) -> SemanticSignalReport:
        counts: Counter[str] = Counter()
        at = self._clock()
        since = at - timedelta(days=WINDOW_DAYS)
        with self._session() as session:
            counts["signals_expired"] += session.signals.retire_expired(
                principal_id,
                before=since,
                rule_version=SEMANTIC_RULE_VERSION,
                prompt_version=PROMPT_VERSION,
                judge_model=self._judge_model,
            )
            constraints = session.signals.open_constraints(principal_id)
            labels = session.signals.project_labels(principal_id)
            own = session.signals.self_addresses(principal_id)
            todo = (
                list(
                    session.signals.candidates(
                        principal_id,
                        since=since,
                        model=self._embed_model,
                        max_bad_outputs=MAX_BAD_OUTPUT_ATTEMPTS,
                        limit=self._budget.max_messages * 2,
                        as_of=at,
                        exclude_addresses=own,
                        rule_version=SEMANTIC_RULE_VERSION,
                        prompt_version=PROMPT_VERSION,
                        judge_model=self._judge_model,
                    )
                )
                if constraints and own
                else []
            )
        if not constraints:
            counts["projects_without_open_constraints"] += 1
            return self._report(counts)
        counts["self_addresses_excluded"] += len(own)
        if not own:
            # Without the owner's addresses every message the owner sent would link
            # to every Project the owner takes part in: refuse rather than link all.
            counts["skipped_no_self_addresses"] += 1
            return self._report(counts)
        if not todo:
            return self._report(counts)
        if not self._model.available():
            counts["skipped_unavailable"] += 1
            return self._report(counts)
        shared = _Pass(constraints=constraints, labels=labels, self_addresses=own, at=at)
        deadline = self._monotonic() + self._budget.max_seconds
        judged = 0
        review_seeds: list[ConstraintReviewSeed] | None = (
            [] if self._resolve_constraint_review is not None else None
        )
        try:
            for row in todo:
                if judged >= self._budget.max_messages or self._monotonic() >= deadline:
                    counts["budget_exhausted"] += 1
                    break
                if self._message(principal_id, row, shared, counts, review_seeds):
                    judged += 1
        except _PassEnded:
            counts["model_unavailable"] += 1
            return self._report(counts)
        if review_seeds:
            self._review(principal_id, review_seeds[0], deadline)
        return self._report(counts)

    def _report(self, counts: Counter[str]) -> SemanticSignalReport:
        return SemanticSignalReport(
            rule_version=SEMANTIC_RULE_VERSION,
            prompt_version=PROMPT_VERSION,
            model=self._judge_model,
            counts={name: count for name, count in sorted(counts.items()) if count},
        )

    def _skip(
        self,
        principal_id: str,
        row: _Candidate,
        reason: SkipReason,
        at: datetime,
        counts: Counter[str],
    ) -> None:
        """Mark a message that is deterministically never judged, and clear its pointers."""
        with self._session() as session:
            counts["signals_retired"] += session.signals.retire_stale(
                principal_id, item_ref=row.message_id, keep_constraint_ids=()
            )
            session.signals.record_scan(
                principal_id,
                message_id=row.message_id,
                content_digest=row.digest,
                outcome=ScanOutcome.SKIPPED.value,
                at=at,
                rule_version=SEMANTIC_RULE_VERSION,
                prompt_version=PROMPT_VERSION,
                judge_model=self._judge_model,
            )
        counts[f"skipped_{reason.value}"] += 1

    def _message(
        self,
        principal_id: str,
        row: _Candidate,
        shared: _Pass,
        counts: Counter[str],
        review_seeds: list[ConstraintReviewSeed] | None,
    ) -> bool:
        """Judge one message; `True` when it spent a judgement of the budget."""
        at = shared.at
        reason = skip_reason(row.subject)
        if reason is not None:
            self._skip(principal_id, row, reason, at, counts)
            return False
        with self._session() as session:
            conversation = sorted(
                project
                for project in session.signals.linked_projects(principal_id, row.message_id)
                if shared.constraints.get(project)
            )
            participants = sorted(
                project
                for project in session.signals.participant_projects(
                    principal_id,
                    row.message_id,
                    as_of=at,
                    exclude_addresses=shared.self_addresses,
                )
                if shared.constraints.get(project) and project not in conversation
            )
            projects = [*conversation, *participants]
            too_many = not conversation and len(projects) > self._max_projects
            text = session.signals.message_text(principal_id, row.message_id)
            vectors = session.index.source_vectors(
                principal_id,
                SemanticSourceKind.COMMUNICATION_MESSAGE,
                row.message_id,
                row.digest,
                model=self._embed_model,
            )
            shown = (
                []
                if too_many or not projects
                else self._nearest(session.index, principal_id, projects, vectors, shared)
            )
        if not projects or text is None:
            counts["skipped_unlinked"] += 1
            return False
        if too_many:
            self._skip(principal_id, row, SkipReason.TOO_MANY_PROJECTS, at, counts)
            return False
        if not vectors:
            counts["skipped_not_indexed"] += 1
            return False
        if not shown:
            # No open Constraint of its Projects is indexed yet (the index lags a new
            # Constraint by one pass): left unmarked, like an unindexed message.
            counts[f"skipped_{SkipReason.NO_CANDIDATES.value}"] += 1
            return False
        if not conversation and shown[0].score < self._min_score:
            self._skip(principal_id, row, SkipReason.NO_CLOSE_CONSTRAINT, at, counts)
            return False
        if participants:
            counts["participant_linked"] += 1
        if len(projects) > 1:
            counts["multi_project"] += 1
        subject, body = text
        outcome = _Judged(keep={})
        self._judge(projects, shown, subject, body, shared.labels, outcome, counts)
        counts["messages_judged"] += 1
        self._write(principal_id, row, outcome, at, counts)
        if review_seeds is not None and not review_seeds:
            candidate = next((entry for entry in shown if entry.project in conversation), None)
            if candidate is not None:
                review_seeds.append(
                    ConstraintReviewSeed(
                        principal_id,
                        candidate.project,
                        row.message_id,
                        row.digest,
                        candidate.candidate.constraint_id,
                    )
                )
        return True

    def _review(self, principal_id: str, seed: ConstraintReviewSeed, deadline: float) -> None:
        """Run one advisory review after the legacy writes, within the sweep deadline."""
        resolver = self._resolve_constraint_review
        if resolver is None:
            return
        try:
            if self._monotonic() >= deadline:
                return
            validate_identifier(principal_id, IdKind.PRINCIPAL)
            if not seed.matches_principal(principal_id):
                return
            validate_identifier(seed.project_id, IdKind.PROJECT)
            validate_identifier(seed.message_id, IdKind.COMMUNICATION_MESSAGE)
            validate_identifier(seed.constraint_id, IdKind.PROJECT_CONSTRAINT)
            if not _SHA256.fullmatch(seed.scan_digest):
                return
            approved = resolver(seed, deadline)
            if type(approved) is not ConstraintReviewPlan or not _valid_review(approved, seed):
                return
            end = min(approved.request.deadline, deadline)
            now = self._monotonic()
            if end <= now:
                return
            request = replace(
                approved.request,
                deadline=end,
                route=replace(
                    approved.request.route,
                    remaining_ms=min(approved.request.route.remaining_ms, int((end - now) * 1000)),
                ),
            )

            def read_current_source(
                principal_id: str, source: SourceScope
            ) -> CurrentReviewSource | None:
                if not _current_review_binding(approved) or self._monotonic() >= end:
                    return None
                current = approved.effects.read_current_source(principal_id, source)
                if not _matches_review_source(current, approved):
                    return None
                if not _current_review_binding(approved) or self._monotonic() >= end:
                    return None
                return current

            execute_local_review(
                request,
                approved.policy,
                replace(approved.effects, read_current_source=read_current_source),
            )
        except Exception:
            # Optional owner/transport failures cannot change the committed legacy scan.
            return

    def _nearest(
        self,
        index: _Index,
        principal_id: str,
        projects: Sequence[str],
        vectors: Sequence[Sequence[float]],
        shared: _Pass,
    ) -> list[_Shown]:
        """The `TOP_K` open Constraints, across all `projects`, nearest to any chunk."""
        open_here = {
            str(constraint["constraint_id"]): (project, constraint)
            for project in projects
            for constraint in shared.constraints.get(project, [])
        }
        best = {
            hit.source_id: hit.score
            for hit in index.nearest_sources(
                principal_id,
                vectors,
                model=self._embed_model,
                source_kinds=(SemanticSourceKind.CONSTRAINT,),
                project_ids=projects,
            )
            if hit.source_id in open_here
        }
        ranked = sorted(best, key=lambda constraint_id: (-best[constraint_id], constraint_id))[
            :TOP_K
        ]
        codes = [
            str(open_here[constraint_id][1]["code"] or constraint_id) for constraint_id in ranked
        ]
        shown: list[_Shown] = []
        for constraint_id, label in zip(ranked, distinct_labels(codes), strict=True):
            project, constraint = open_here[constraint_id]
            shown.append(
                _Shown(
                    candidate=JudgeCandidate(
                        constraint_id=constraint_id,
                        label=label,
                        title=first_line(constraint["description"]),
                        status=constraint["status"],
                        project=_label(project, shared.labels),
                    ),
                    project=project,
                    score=best[constraint_id],
                )
            )
        return shown

    def _judge(
        self,
        projects: Sequence[str],
        shown: Sequence[_Shown],
        subject: str | None,
        body: str | None,
        labels: Mapping[str, tuple[str, str | None]],
        outcome: _Judged,
        counts: Counter[str],
    ) -> None:
        """One judgement over the shown Constraints of every candidate Project."""
        others = [ProjectLabel(*label) for other, label in labels.items() if other not in projects]
        request = JudgeRequest(
            task=JUDGE_TASK,
            prompt_version=PROMPT_VERSION,
            system=judge_system_prompt([_label(project, labels) for project in projects], others),
            user=judge_user_prompt(
                [entry.candidate for entry in shown], subject=subject, body=body
            ),
            json_schema=None,
            max_input_chars=MAX_PROMPT_CHARS,
        )
        try:
            result = self._model.judge(request)
        except LocalModelUnavailable:
            # One failed call (a 500, a timeout) is not a sleeping Mac: only a fresh
            # probe that also fails ends the pass. Otherwise the answer is treated as
            # unreadable, under the same bounded retry.
            if not self._model.available(fresh=True):
                raise _PassEnded from None
            counts["judge_call_failed"] += 1
            outcome.bad_output = True
            return
        except LocalModelBadOutput:
            counts["judge_bad_output"] += 1
            outcome.bad_output = True
            return
        counts["judgements"] += 1
        answered = relevant_labels(result.output)
        if answered is None:
            counts["judge_bad_output"] += 1
            outcome.bad_output = True
            return
        by_label = {entry.candidate.label: entry for entry in shown}
        for label in answered:
            entry = by_label.get(label)
            if entry is None:
                counts["unknown_codes_dropped"] += 1
                continue
            outcome.keep[entry.candidate.constraint_id] = entry.project

    def _write(
        self,
        principal_id: str,
        row: _Candidate,
        outcome: _Judged,
        at: datetime,
        counts: Counter[str],
    ) -> None:
        """One transaction: the signals, the retirement of stale ones, and the scan."""
        with self._session() as session:
            for constraint_id, project in sorted(outcome.keep.items()):
                result = session.signals.upsert(
                    principal_id,
                    project_id=project,
                    constraint_id=constraint_id,
                    item_ref=row.message_id,
                    item_time=row.message_time,
                    score=SEMANTIC_SCORE,
                    at=at,
                    rule_version=SEMANTIC_RULE_VERSION,
                    prompt_version=PROMPT_VERSION,
                    judge_model=self._judge_model,
                )
                counts[f"signals_{result}"] += 1
            if not outcome.bad_output:
                counts["signals_retired"] += session.signals.retire_stale(
                    principal_id, item_ref=row.message_id, keep_constraint_ids=sorted(outcome.keep)
                )
            session.signals.record_scan(
                principal_id,
                message_id=row.message_id,
                content_digest=row.digest,
                outcome=(
                    ScanOutcome.BAD_OUTPUT if outcome.bad_output else ScanOutcome.JUDGED
                ).value,
                at=at,
                rule_version=SEMANTIC_RULE_VERSION,
                prompt_version=PROMPT_VERSION,
                judge_model=self._judge_model,
            )


def _valid_review(approved: ConstraintReviewPlan, seed: ConstraintReviewSeed) -> bool:
    binding, request = approved.binding, approved.request
    if type(request) is not LocalReviewRequest:
        return False
    principal = request.principal
    return (
        type(binding) is ConstraintReviewBinding
        and binding.seed == seed
        and type(binding.message) is EvidenceUnitIdentity
        and type(binding.constraint) is EvidenceUnitIdentity
        and binding.message.source_id == seed.message_id
        and binding.constraint.source_id == seed.constraint_id
        and type(principal) is Principal
        and principal.may_hold_authority
        and seed.matches_principal(principal.principal_id)
        and request.route.source.kind is SourceKind.CONSTRAINT
        and request.route.authority is Authority.PERMITTED
        and Trigger.MATERIAL in request.route.triggers
        and request.route.evidence_count == 2
        and type(request.deadline) is float
        and math.isfinite(request.deadline)
        and type(approved.policy) is RoutePolicy
        and type(approved.effects) is LocalReviewEffects
    )


def _current_review_binding(approved: ConstraintReviewPlan) -> bool:
    current = approved.read_current_binding()
    return type(current) is ConstraintReviewBinding and current == approved.binding


def _matches_review_source(
    current: CurrentReviewSource | None, approved: ConstraintReviewPlan
) -> bool:
    if type(current) is not CurrentReviewSource or type(current.units) is not tuple:
        return False
    if len(current.units) != 2 or any(
        type(unit) is not AuthorizedEvidenceUnit for unit in current.units
    ):
        return False
    expected = {approved.binding.message, approved.binding.constraint}
    if {unit.identity for unit in current.units} != expected:
        return False
    return any(
        unit.identity == approved.binding.constraint
        and unit.reference_id == approved.request.claim_reference
        for unit in current.units
    )


def _label(project: str, labels: Mapping[str, tuple[str, str | None]]) -> ProjectLabel:
    """How the prompt names a Project: its name and number, else its identifier."""
    known = labels.get(project)
    return ProjectLabel(*known) if known else ProjectLabel(project)
