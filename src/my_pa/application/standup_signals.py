"""WP-SUS-2: standup update packs -- the signal pass, the pack, the list and the review.

**The pass** (`StandupSignalPass.sweep`) runs on the cycles plane after the vector
index pass. It finds standups that need a pack: a standup Meeting (of the
configured series, or one a list snapshot was linked to) in the lookback window
with a current transcript and/or a notebook transcription, and a list snapshot
(the one linked to the Meeting, else the newest dated on or before it). One run per
idempotency key (Meeting, snapshot, transcript and notebook versions, rule, prompt
and model versions, and a digest of the pass's thresholds, mail bound and project
map): a new transcript, a new notebook, a new prompt or new settings is a new run.

**Only over a ready index, and never without its notebook.** A run is opened only
when the Meeting's current transcript has chunks under the embedding model and
every live item with text has vectors (else `skipped_not_indexed`: the next pass
looks again), so a half-built index never yields a permanent false `unaddressed`.
A notebook that is absent is no notebook; one that could not be read skips the
standup for this pass (`notebook_read_failed`), never a run read without it.

For each live item (status not `closed`) of the snapshot, cheapest first:

a. **Notebook** (no model): the transcription's row with the item's key
   (`notebook_confirmed`), else a handwritten row whose title is the item's
   (`best_title_match`: at or above `match_threshold` and clear of the runner-up,
   the row's member's items first; `notebook_title_match`, a judgement). `DONE`
   suggests `closed`, `BLOCKED` `blocked`, `CANCEL` `closed`; ink text becomes the
   update.
b. **Transcript**: the item's stored vectors (index kind `standup_item`) rank the
   transcript's stored chunks, kept to the item member's span when the transcript
   names the member (speaker labels or person sections); when it does not (the
   owner has no turns of their own, or speakers are anonymous) the whole
   transcript's nearest chunks are used. The nearest `TOP_SEGMENTS` are shown to
   the judge (`ITEM_PROMPT_VERSION`). A quote outside the segments shown is
   dropped (`unknown_range_dropped`).
c. **Mail**: messages since the previous snapshot's date linked to the item's
   Project(s) by the semantic constraint sweep's own links (conversation or
   participant), ranked by the item's vectors (`nearest_among`); those at or above
   `mail_min_score`, at most `max_mail_per_item`, are shown to the judge
   (`MAIL_PROMPT_VERSION`), which answers relevant and a one-line gist.
d. **Prior** (cite only): the item's Latest Update in the previous snapshot, when it
   differs, and the nearest earlier meeting note or transcript chunk of the
   `PRIOR_WINDOW_DAYS` before the standup.

**One batched read per standup.** The items' vectors, their ranking of the
transcript's chunks, of the linked mail and of the earlier notes are each one
index read per standup (`current_vectors`, `nearest_chunks`, `nearest_among`,
`nearest_each`), held for the run; no index read is made per item.

An item with notebook, transcript or mail evidence gets one `item_update` signal;
one with none gets an `unaddressed` signal (prior citations do not count as
evidence that it was addressed). An item whose Project is `TBD` gets a
`project_suggestion` from the strongest evidence that names one (a notebook row's
project code, the Project the relevant mail is linked to, the item's own words),
through the configured project vocabulary. Handwritten notebook rows and, per
member span, the transcript's new action items (`NEW_ITEMS_PROMPT_VERSION`) that
match no live item become `new_item` drafts of a whole row. A handwritten row in a
page's Notes section is drafted only when it reads as an action item (its first
word, after any project code, an imperative such as `call`, `send` or `follow`,
or a `TODO` / `Action` marker, `looks_like_action`); other notes are counted
(`notes_rows_skipped`), never drafted. A row whose title matches two items about
equally is neither (`notebook_rows_ambiguous`).

**Budget and the sleeping Mac.** At most `max_items` items and `max_seconds` per
pass. The model unreachable before the pass is `skipped_unavailable`; a failed
call ends the pass (`model_unavailable`) only when a fresh probe also fails, and
the unit being read is not marked, so the next pass resumes there. A failed call
while the probe answers, or an unreadable answer, is counted and the unit is read
again later, up to `MAX_BAD_OUTPUT_ATTEMPTS`; then it is finished with the evidence
it has (a transcript judgement survives a mail judge that gave up), and a judge
that gave up is never read as `unaddressed`: with no other evidence the item gets
no signal (`judge_gave_up`). Each unit's signals and progress are one
transaction. A standup that fails for any other reason is counted
(`standup_failed`) and the pass goes on to the next one.

**The reads.** `pack_payload` builds one page of the update pack of a Meeting's
last complete run (a running one only before the first completes; a new run
replaces the pack when it completes): items with something to say, new-item
drafts, the unaddressed list, under `MAX_PACK_PAGE_BYTES`. Each item and
unaddressed entry carries `member_entity` and `name_checks` (WP-ELR-2b,
`domain.search.entity_name_checks`), from the entity directory read once per call.
Its cursor is bound to the run and keyed by a stable sort key (section, list
row, subject digest), so a signal decided between two pages shifts nothing, and a
cursor from a run that is no longer served is refused (`conflict`). `list_payload` pages the stored
signals; `review_payload` applies or dismisses signals, compare-and-swap on their
version.

Counts are closed names and integers; nothing here logs, and no mail, transcript
or notebook text leaves except into the signals a person reviews.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from my_pa.application.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
)
from my_pa.contracts.local_model import (
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.contracts.ports import FileWorkspaceEntry, FileWorkspaceStore
from my_pa.domain.common.citation import citation
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.time import utc_now
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.identity.operation import Capability, granted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.meeting.standup_list import SnapshotSummary, StandupItem, StandupStatus
from my_pa.domain.meeting.standup_notebook import (
    MAX_NOTEBOOK_CHARS,
    NOTEBOOK_PARSER_VERSION,
    NotebookRow,
    NotebookSection,
    ProjectVocabulary,
    best_title_match,
    is_notebook_transcription_name,
    looks_like_action,
    normalise_title,
    read_notebook,
    same_person,
    strip_title,
    title_match_score,
)
from my_pa.domain.meeting.standup_signals import (
    ITEM_JUDGE_TASK,
    ITEM_PROMPT_VERSION,
    MAIL_JUDGE_TASK,
    MAIL_PROMPT_VERSION,
    MAX_BAD_OUTPUT_ATTEMPTS,
    MAX_EVIDENCE,
    MAX_PACK_PAGE_BYTES,
    MAX_PROMPT_CHARS,
    MAX_SEGMENT_CHARS,
    NEW_ITEMS_JUDGE_TASK,
    NEW_ITEMS_PROMPT_VERSION,
    PACK_EVIDENCE,
    SIGNAL_RULE_VERSION,
    TOP_SEGMENTS,
    Confidence,
    Evidence,
    EvidenceKind,
    ItemJudgement,
    JudgedItem,
    Segment,
    SignalDraft,
    SignalKind,
    SignalState,
    StatusHint,
    draft_row,
    excerpt,
    format_seconds,
    item_judge_system_prompt,
    item_judge_user_prompt,
    mail_judge_system_prompt,
    mail_judge_user_prompt,
    member_spans,
    new_items_system_prompt,
    new_items_user_prompt,
    overlaps,
    page_units,
    read_item_judgement,
    read_mail_judgement,
    read_new_items,
    update_line,
)
from my_pa.domain.search.entity_links import DirectoryEntry
from my_pa.domain.search.entity_name_checks import NameCheckDirectory
from my_pa.domain.search.semantic_sources import (
    SemanticSourceKind,
    chunk_transcript,
    clean_mail_text,
)

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "StandupSignalPass",
    "StandupSignalReport",
    "StandupSignalSettings",
    "list_payload",
    "pack_payload",
    "review_payload",
    "standup_entity_names_allowed",
]

#: Units per pack page by default, and the most a page may ask for.
DEFAULT_LIMIT: Final = 60
MAX_LIMIT: Final = 200
#: The unit keys of the two non-item units.
_NOTEBOOK_NEW: Final = "notebook:new"
_MEMBER: Final = "member:"
#: The most of one member span shown to the new-item reader.
_SPAN_CHARS: Final = 3500
_TBD: Final = frozenset({"", "tbd", "tba", "n/a", "none", "unknown"})
_PAGE: Final = 200


# --- what the pass needs from the stores ------------------------------------------------


class _Meeting(Protocol):
    @property
    def meeting_id(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def start_at(self) -> datetime: ...
    @property
    def timezone_name(self) -> str: ...
    @property
    def transcript_id(self) -> str | None: ...


class _Run(Protocol):
    @property
    def run_id(self) -> str: ...
    @property
    def meeting_id(self) -> str: ...
    @property
    def snapshot_id(self) -> str: ...
    @property
    def state(self) -> str: ...
    @property
    def done_units(self) -> tuple[str, ...]: ...
    @property
    def bad_outputs(self) -> Mapping[str, int]: ...
    @property
    def items_total(self) -> int: ...
    @property
    def items_done(self) -> int: ...
    @property
    def judge_model(self) -> str: ...
    @property
    def item_prompt_version(self) -> str: ...


class _ChunkScore(Protocol):
    @property
    def chunk_no(self) -> int: ...
    @property
    def score(self) -> float: ...
    @property
    def locator(self) -> Mapping[str, object] | None: ...
    @property
    def text_digest(self) -> str: ...


class _SourceScore(Protocol):
    @property
    def source_id(self) -> str: ...
    @property
    def score(self) -> float: ...


class _Hit(Protocol):
    @property
    def source_kind(self) -> str: ...
    @property
    def source_id(self) -> str: ...
    @property
    def chunk_no(self) -> int: ...
    @property
    def score(self) -> float: ...
    @property
    def locator(self) -> Mapping[str, object] | None: ...


class SignalStore(Protocol):
    """The slice of `persistence.standup_signals.SqlStandupSignalStore` used here."""

    def standup_meetings(
        self, principal_id: str, *, series_ids: Sequence[str], since: datetime, until: datetime
    ) -> Sequence[_Meeting]: ...
    def meeting(self, principal_id: str, meeting_id: str) -> _Meeting | None: ...
    def transcript_text(self, principal_id: str, transcript_id: str) -> str | None: ...
    def snapshot_for(
        self, principal_id: str, meeting_id: str, on: date
    ) -> tuple[SnapshotSummary, SnapshotSummary | None] | None: ...
    def snapshot(self, principal_id: str, snapshot_id: str) -> SnapshotSummary | None: ...
    def items(self, principal_id: str, snapshot_id: str) -> tuple[StandupItem, ...]: ...
    def linked_messages(
        self,
        principal_id: str,
        project_ids: Sequence[str],
        *,
        since: datetime,
        until: datetime,
        as_of: datetime,
        exclude_addresses: Sequence[str],
    ) -> list[tuple[str, str]]: ...
    def self_addresses(self, principal_id: str) -> tuple[str, ...]: ...
    def message_text(
        self, principal_id: str, message_id: str
    ) -> tuple[str | None, str | None] | None: ...
    def project_labels(self, principal_id: str) -> dict[str, tuple[str, str | None]]: ...
    def name_check_directory(
        self, principal_id: str
    ) -> tuple[Sequence[DirectoryEntry], frozenset[str]]: ...
    def run_by_key(self, principal_id: str, idempotency_key: str) -> _Run | None: ...
    def open_run(
        self,
        principal_id: str,
        *,
        meeting_id: str,
        snapshot_id: str,
        idempotency_key: str,
        transcript_id: str | None,
        notebook_sha256: str | None,
        rule_version: str,
        item_prompt_version: str,
        mail_prompt_version: str,
        new_items_prompt_version: str,
        judge_model: str,
        items_total: int,
        at: datetime,
    ) -> _Run: ...
    def record_unit(
        self,
        principal_id: str,
        run_id: str,
        unit: str,
        signals: Sequence[SignalDraft],
        *,
        item: bool,
        judge_calls: int,
        bad_outputs: int,
        done: bool,
        at: datetime,
    ) -> dict[str, int]: ...
    def complete_run(self, principal_id: str, run_id: str, at: datetime) -> None: ...
    def latest_run(self, principal_id: str, meeting_id: str | None) -> _Run | None: ...
    def run_signals(
        self, principal_id: str, run_id: str, *, decided: bool = False
    ) -> list[dict[str, object]]: ...
    def list_signals(
        self,
        principal_id: str,
        meeting_id: str,
        *,
        state: str | None,
        signal_kind: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, object]: ...
    def review(
        self,
        principal_id: str,
        reviews: Sequence[Mapping[str, object]],
        *,
        origin: str,
        at: datetime,
    ) -> list[dict[str, object]]: ...


class SignalIndex(Protocol):
    """The slice of `persistence.embedding_chunks.SqlChunkRepository` used here."""

    def current_vectors(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        *,
        model: str,
    ) -> Mapping[str, Sequence[tuple[float, ...]]]: ...
    def nearest_chunks(
        self,
        principal_id: str,
        queries: Mapping[str, Sequence[Sequence[float]]],
        *,
        model: str,
        kind: SemanticSourceKind,
        source_id: str,
    ) -> Mapping[str, Sequence[_ChunkScore]]: ...
    def nearest_among(
        self,
        principal_id: str,
        queries: Mapping[str, Sequence[Sequence[float]]],
        *,
        model: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        include_derived: bool = False,
    ) -> Mapping[str, Sequence[_SourceScore]]: ...
    def nearest_each(
        self,
        principal_id: str,
        queries: Mapping[str, Sequence[Sequence[float]]],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        from_utc: datetime,
        to_utc: datetime,
    ) -> Mapping[str, _Hit]: ...


class SignalSession(Protocol):
    """One transaction: the signal store and the index over one connection."""

    @property
    def store(self) -> SignalStore: ...

    @property
    def index(self) -> SignalIndex: ...


type Sessions = Callable[[], AbstractContextManager[SignalSession]]


def _meeting_citation(meeting: _Meeting) -> str:
    """WP-CITE: the standup Meeting as its citation in a row's `source`, never a bare id."""
    return citation(
        IdKind.MEETING, meeting.meeting_id, {"title": meeting.title, "start_at": meeting.start_at}
    )


@dataclass(frozen=True, slots=True)
class StandupSignalSettings:
    """What the pass reads and how much it may do."""

    workspace_id: str
    notebook_prefix: str
    vocabulary: ProjectVocabulary
    series_ids: tuple[str, ...] = ()
    lookback_days: int = 14
    max_items: int = 40
    max_seconds: float = 240.0
    match_threshold: float = 0.6
    mail_min_score: float = 0.40
    max_mail_per_item: int = 1
    prior_min_score: float = 0.55

    def __post_init__(self) -> None:
        if self.max_items < 1 or self.max_seconds <= 0 or self.lookback_days < 1:
            raise ValueError("a standup signal budget is positive")
        if not 0.0 < self.match_threshold <= 1.0 or not 0.0 <= self.mail_min_score <= 1.0:
            raise ValueError("thresholds are in 0..1")


@dataclass(frozen=True, slots=True)
class StandupSignalReport:
    """What one pass did, as closed count names (never an identifier or any text)."""

    rule_version: str
    prompt_version: str
    model: str
    counts: Mapping[str, int]


class _PassEnded(Exception):  # noqa: N818 - control flow, never raised out of the pass
    """The model went away mid-pass: stop, mark nothing more."""


class _ModelAsleep(Exception):  # noqa: N818 - control flow, never raised out of the pass
    """The model was asleep when the first standup needing it came up: skip the pass."""


class _BadAnswer(Exception):  # noqa: N818 - control flow inside one unit
    """The judge's answer for this unit was unreadable (or its call failed)."""


@dataclass(slots=True)
class _Standup:
    """Everything one run's units share (`owner`: the server-resolved Principal)."""

    owner: str
    meeting: _Meeting
    on: date
    snapshot: SnapshotSummary
    previous: SnapshotSummary | None
    live: list[StandupItem]
    transcript_id: str | None
    transcript: str | None
    notebook_name: str | None
    #: The notebook rows naming each item, and whether each names it by its key.
    rows_by_item: dict[str, list[tuple[NotebookRow, bool]]]
    new_rows: list[NotebookRow]
    prior: dict[str, StandupItem]
    vectors: Mapping[str, Sequence[tuple[float, ...]]]
    labels: dict[str, tuple[str, str | None]]
    label_projects: dict[str, list[str]]
    #: The run's vector cache: each item's ranking of the transcript's chunks, its
    #: candidate mail `(message_id, project_id)` above `mail_min_score` (at most
    #: `max_mail_per_item`), and its nearest earlier note, each read once per standup.
    chunks: dict[str, Sequence[_ChunkScore]] = field(default_factory=dict)
    mail: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    earlier: dict[str, _Hit] = field(default_factory=dict)


class _NotebookFailed(Exception):  # noqa: N818 - control flow inside one standup
    """The notebook transcription exists (or may) but could not be read."""


#: An earlier note is cited from this many days before the standup.
PRIOR_WINDOW_DAYS: Final = 30


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def subject_of_new(title: str) -> str:
    """A new item's subject key: `new:` and 16 hex of its normalised title's digest."""
    return "new:" + hashlib.sha256(normalise_title(title).encode()).hexdigest()[:16]


def _is_tbd(label: str | None) -> bool:
    return (label or "").strip().casefold() in _TBD


def _has_text(item: StandupItem) -> bool:
    """Whether the index embeds the item at all (it skips an item with no text)."""
    return any((value or "").strip() for value in (item.title, item.latest_update, item.blocker))


class StandupSignalPass:
    """Builds update-pack signals for standups that need one (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        files: Callable[[str], FileWorkspaceStore],
        model: LocalModelPort,
        embed_model: str,
        judge_model: str,
        settings: StandupSignalSettings,
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._files = files
        self._model = model
        self._embed_model = embed_model
        self._judge_model = judge_model
        self._settings = settings
        self._clock = clock
        self._monotonic = monotonic
        #: Whether this pass has confirmed the model is up (probed lazily, on need).
        self._model_checked = False

    # --- the pass ---------------------------------------------------------------------

    def sweep(self, principal_id: str) -> StandupSignalReport:
        counts: Counter[str] = Counter()
        now = self._clock()
        with self._sessions() as session:
            meetings = list(
                session.store.standup_meetings(
                    principal_id,
                    series_ids=self._settings.series_ids,
                    since=now - timedelta(days=self._settings.lookback_days),
                    until=now,
                )
            )
        counts["standups_seen"] += len(meetings)
        if not meetings:
            return self._report(counts)
        # Probed lazily, only once a standup actually needs judging: a pass whose
        # standups are all current (or sourceless) never touches the model.
        self._model_checked = False
        deadline = self._monotonic() + self._settings.max_seconds
        budget = [self._settings.max_items]
        try:
            for meeting in meetings:
                if budget[0] <= 0 or self._monotonic() >= deadline:
                    counts["budget_exhausted"] += 1
                    break
                try:
                    self._standup(principal_id, meeting, now, deadline, budget, counts)
                except (_PassEnded, _ModelAsleep):
                    raise
                except Exception:  # one bad standup never starves the rest
                    counts["standup_failed"] += 1
        except _ModelAsleep:
            counts["skipped_unavailable"] += 1
        except _PassEnded:
            counts["model_unavailable"] += 1
        return self._report(counts)

    def _report(self, counts: Counter[str]) -> StandupSignalReport:
        return StandupSignalReport(
            rule_version=SIGNAL_RULE_VERSION,
            prompt_version=ITEM_PROMPT_VERSION,
            model=self._judge_model,
            counts={name: count for name, count in sorted(counts.items()) if count},
        )

    def _key(
        self, meeting_id: str, snapshot_id: str, transcript: str | None, notebook: str | None
    ) -> str:
        material = json.dumps(
            [
                meeting_id,
                snapshot_id,
                transcript,
                notebook,
                SIGNAL_RULE_VERSION,
                NOTEBOOK_PARSER_VERSION,
                ITEM_PROMPT_VERSION,
                MAIL_PROMPT_VERSION,
                NEW_ITEMS_PROMPT_VERSION,
                self._judge_model,
                self._embed_model,
                self._settings_digest(),
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode()).hexdigest()

    def _settings_digest(self) -> str:
        """The settings that change what a run drafts: thresholds, mail bound, project map."""
        settings = self._settings
        material = json.dumps(
            {
                "match_threshold": settings.match_threshold,
                "mail_min_score": settings.mail_min_score,
                "max_mail_per_item": settings.max_mail_per_item,
                "prior_min_score": settings.prior_min_score,
                "project_map": sorted(
                    (label, sorted(terms)) for label, terms in settings.vocabulary.terms.items()
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode()).hexdigest()[:16]

    def _standup(
        self,
        principal_id: str,
        meeting: _Meeting,
        now: datetime,
        deadline: float,
        budget: list[int],
        counts: Counter[str],
    ) -> None:
        on = meeting.start_at.astimezone(_zone(meeting.timezone_name)).date()
        with self._sessions() as session:
            found = session.store.snapshot_for(principal_id, meeting.meeting_id, on)
        if found is None:
            counts["skipped_no_snapshot"] += 1
            return
        try:
            notebook = self._notebook(on, counts)
        except _NotebookFailed:
            counts["notebook_read_failed"] += 1
            return
        if meeting.transcript_id is None and notebook is None:
            counts["skipped_no_source"] += 1
            return
        snapshot, previous = found
        key = self._key(
            meeting.meeting_id,
            snapshot.snapshot_id,
            meeting.transcript_id,
            notebook[0] if notebook else None,
        )
        with self._sessions() as session:
            run = session.store.run_by_key(principal_id, key)
        if run is not None and run.state == "complete":
            counts["standups_current"] += 1
            return
        standup = self._prepare(principal_id, meeting, on, snapshot, previous, notebook, counts)
        if standup is None:
            counts["skipped_not_indexed"] += 1
            return
        if not self._model_checked:
            if not self._model.available():
                raise _ModelAsleep
            self._model_checked = True
        with self._sessions() as session:
            run = session.store.open_run(
                principal_id,
                meeting_id=meeting.meeting_id,
                snapshot_id=snapshot.snapshot_id,
                idempotency_key=key,
                transcript_id=meeting.transcript_id,
                notebook_sha256=notebook[0] if notebook else None,
                rule_version=SIGNAL_RULE_VERSION,
                item_prompt_version=ITEM_PROMPT_VERSION,
                mail_prompt_version=MAIL_PROMPT_VERSION,
                new_items_prompt_version=NEW_ITEMS_PROMPT_VERSION,
                judge_model=self._judge_model,
                items_total=len(standup.live),
                at=now,
            )
        counts["runs_opened" if not run.done_units else "runs_resumed"] += 1
        units = self._units(standup)
        pending = [unit for unit in units if unit[0] not in run.done_units]
        unfinished = 0
        for unit, work in pending:
            if budget[0] <= 0 or self._monotonic() >= deadline:
                counts["budget_exhausted"] += 1
                return
            with self._sessions() as session:
                current = session.store.run_by_key(principal_id, key)
            if current is None:  # pragma: no cover - the run was just opened
                return
            attempts = current.bad_outputs.get(unit, 0)
            judge_calls: Counter[str] = Counter()
            try:
                signals = work(
                    standup, judge_calls, counts, attempts + 1 >= MAX_BAD_OUTPUT_ATTEMPTS
                )
                bad = 0
            except _BadAnswer:
                signals, bad = [], 1
            is_item = not unit.startswith((_MEMBER, _NOTEBOOK_NEW))
            done = bad == 0
            with self._sessions() as session:
                written = session.store.record_unit(
                    principal_id,
                    current.run_id,
                    unit,
                    signals,
                    item=is_item,
                    judge_calls=judge_calls["calls"],
                    bad_outputs=bad,
                    done=done,
                    at=self._clock(),
                )
            for name, count in written.items():
                counts[f"signals_{name}"] += count
            if is_item:
                budget[0] -= 1
                counts["items_read" if done else "items_retry"] += 1
            unfinished += 0 if done else 1
        if unfinished:
            # A unit the judge garbled is retried by the next pass (at most
            # `MAX_BAD_OUTPUT_ATTEMPTS` times in all); the run stays open until then.
            counts["runs_left_open"] += 1
            return
        with self._sessions() as session:
            session.store.complete_run(principal_id, run.run_id, self._clock())
        counts["runs_completed"] += 1

    # --- preparing a run ----------------------------------------------------------------

    def _notebook(self, on: date, counts: Counter[str]) -> tuple[str, str, str] | None:
        """`(sha256, text, file name)` of the standup's notebook transcription.

        `None` when there is none (no folder for the date, or no transcription in
        it); raises `_NotebookFailed` when one may exist but could not be read (the
        workspace is unavailable, a listing or read failed, the bytes are too large
        or do not match their digest).
        """
        try:
            store = self._files(self._settings.workspace_id)
        except LookupError:
            raise _NotebookFailed from None
        found: list[FileWorkspaceEntry] = []
        for folder in (f"{on:%Y%m%d}", on.isoformat()):
            path = f"{self._settings.notebook_prefix.rstrip('/')}/{folder}"
            try:
                after: str | None = None
                while True:
                    page = store.list_directory(path, after=after, page_size=_PAGE)
                    found.extend(
                        entry
                        for entry in page.entries
                        if entry.kind is EntryKind.FILE
                        and is_notebook_transcription_name(entry.name)
                    )
                    if page.next_after is None:
                        break
                    after = page.next_after
            except FilesRefusal as refusal:
                if refusal.reason is FilesReason.NOT_FOUND:
                    continue
                raise _NotebookFailed from None
            except Exception:
                raise _NotebookFailed from None
        if not found:
            return None
        newest = max(found, key=lambda entry: (entry.mtime_ns, entry.name))
        try:
            observed = store.stat(newest.path, include_sha256=True)
            if observed.sha256 is None or (observed.size or 0) > MAX_NOTEBOOK_CHARS * 4:
                raise _NotebookFailed
            reader = store.open_download(observed.path, expected_version=observed.version)
            try:
                data = b"".join(reader.read_range(0, reader.size))
            finally:
                reader.close()
        except _NotebookFailed:
            raise
        except Exception:
            raise _NotebookFailed from None
        if hashlib.sha256(data).hexdigest() != observed.sha256:
            raise _NotebookFailed
        counts["notebooks_read"] += 1
        return observed.sha256, data.decode("utf-8", errors="replace"), newest.name

    def _prepare(
        self,
        principal_id: str,
        meeting: _Meeting,
        on: date,
        snapshot: SnapshotSummary,
        previous: SnapshotSummary | None,
        notebook: tuple[str, str, str] | None,
        counts: Counter[str],
    ) -> _Standup | None:
        """Everything the run's units share, in one transaction; `None` when the index
        is not ready (module docstring)."""
        model = self._embed_model
        with self._sessions() as session:
            store, index = session.store, session.index
            items = store.items(principal_id, snapshot.snapshot_id)
            live = [item for item in items if item.status is not StandupStatus.CLOSED]
            ids = {f"{snapshot.list_name}:{item.item_key}": item.item_key for item in live}
            found = index.current_vectors(
                principal_id, SemanticSourceKind.STANDUP_ITEM, list(ids), model=model
            )
            vectors = {ids[source_id]: list(vecs) for source_id, vecs in found.items() if vecs}
            if any(item.item_key not in vectors and _has_text(item) for item in live):
                return None
            transcript = (
                store.transcript_text(principal_id, meeting.transcript_id)
                if meeting.transcript_id
                else None
            )
            transcript_id = meeting.transcript_id if transcript is not None else None
            if transcript_id is not None and not index.current_vectors(
                principal_id, SemanticSourceKind.MEETING_TRANSCRIPT, [transcript_id], model=model
            ):
                return None
            prior = (
                {item.item_key: item for item in store.items(principal_id, previous.snapshot_id)}
                if previous is not None
                else {}
            )
            labels = store.project_labels(principal_id)
            label_projects = self._label_projects(labels)
            chunks = (
                dict(
                    index.nearest_chunks(
                        principal_id,
                        vectors,
                        model=model,
                        kind=SemanticSourceKind.MEETING_TRANSCRIPT,
                        source_id=transcript_id,
                    )
                )
                if transcript_id is not None and vectors
                else {}
            )
            since_day = previous.as_of_date if previous is not None else on - timedelta(days=7)
            mail_since = datetime.combine(
                since_day, day_time(0), tzinfo=_zone(meeting.timezone_name)
            ).astimezone(UTC)
            mail = self._rank_mail(
                store, index, principal_id, meeting, live, vectors, label_projects, mail_since
            )
            earlier = (
                dict(
                    index.nearest_each(
                        principal_id,
                        vectors,
                        model=model,
                        source_kinds=(
                            SemanticSourceKind.MEETING_NOTE,
                            SemanticSourceKind.MEETING_TRANSCRIPT,
                        ),
                        from_utc=meeting.start_at - timedelta(days=PRIOR_WINDOW_DAYS),
                        to_utc=meeting.start_at,
                    )
                )
                if vectors
                else {}
            )
        parsed = read_notebook(notebook[1]) if notebook else None
        counts["notebook_rows_unparsed"] += parsed.unparsed if parsed is not None else 0
        if parsed is not None and not parsed.rows:
            counts["notebook_no_rows"] += 1
        rows_by_item, new_rows = self._match_rows(
            parsed.rows if parsed is not None else (), live, counts
        )
        return _Standup(
            owner=principal_id,
            meeting=meeting,
            on=on,
            snapshot=snapshot,
            previous=previous,
            live=live,
            transcript_id=transcript_id,
            transcript=transcript,
            notebook_name=notebook[2] if notebook else None,
            rows_by_item=rows_by_item,
            new_rows=new_rows,
            prior=prior,
            vectors=vectors,
            labels=labels,
            label_projects=label_projects,
            chunks=chunks,
            mail=mail,
            earlier=earlier,
        )

    def _projects_of(
        self, item: StandupItem, label_projects: Mapping[str, Sequence[str]]
    ) -> tuple[str, ...]:
        """The Projects an item's mail may be linked to (every list Project when `TBD`)."""
        label = None if _is_tbd(item.project_label) else (item.project_label or "").strip()
        return tuple(
            sorted(
                {
                    project
                    for name, ids in label_projects.items()
                    if label is None or name.casefold() == label.casefold()
                    for project in ids
                }
            )
        )

    def _rank_mail(
        self,
        store: SignalStore,
        index: SignalIndex,
        principal_id: str,
        meeting: _Meeting,
        live: Sequence[StandupItem],
        vectors: Mapping[str, Sequence[tuple[float, ...]]],
        label_projects: Mapping[str, Sequence[str]],
        since: datetime,
    ) -> dict[str, list[tuple[str, str]]]:
        """Each item's candidate mail: one linked-message read per Project set, one ranking."""
        own = store.self_addresses(principal_id)
        if not own:
            return {}
        wanted = {
            item.item_key: projects
            for item in live
            if item.item_key in vectors and (projects := self._projects_of(item, label_projects))
        }
        linked: dict[tuple[str, ...], dict[str, str]] = {}
        for projects in sorted(set(wanted.values())):
            project_of: dict[str, str] = {}
            for message_id, project in store.linked_messages(
                principal_id,
                projects,
                since=since,
                until=meeting.start_at,
                as_of=meeting.start_at,
                exclude_addresses=own,
            ):
                project_of.setdefault(message_id, project)
            linked[projects] = project_of
        candidates = sorted({message for found in linked.values() for message in found})
        if not candidates:
            return {}
        ranked = index.nearest_among(
            principal_id,
            {key: vectors[key] for key in wanted},
            model=self._embed_model,
            kind=SemanticSourceKind.COMMUNICATION_MESSAGE,
            source_ids=candidates,
        )
        mail: dict[str, list[tuple[str, str]]] = {}
        for key, projects in wanted.items():
            project_of = linked[projects]
            picks = [
                (hit.source_id, project_of[hit.source_id])
                for hit in ranked.get(key, ())
                if hit.source_id in project_of and hit.score >= self._settings.mail_min_score
            ][: self._settings.max_mail_per_item]
            if picks:
                mail[key] = picks
        return mail

    def _label_projects(self, labels: Mapping[str, tuple[str, str | None]]) -> dict[str, list[str]]:
        """Each list Project label's Projects: those whose name holds the label's words."""
        found: dict[str, list[str]] = {}
        for label in self._settings.vocabulary.terms:
            words = normalise_title(label).split()
            found[label] = sorted(
                project_id
                for project_id, (name, _) in labels.items()
                if words and all(word in normalise_title(name).split() for word in words)
            )
        return found

    def _match_rows(
        self, rows: Sequence[NotebookRow], live: Sequence[StandupItem], counts: Counter[str]
    ) -> tuple[dict[str, list[tuple[NotebookRow, bool]]], list[NotebookRow]]:
        """Keyed rows by item; keyless rows by a clear title match, else new candidates."""
        by_item: dict[str, list[tuple[NotebookRow, bool]]] = {}
        new: list[NotebookRow] = []
        by_key = {item.item_key: item for item in live}
        for row in rows:
            if row.item_key is not None:
                known = by_key.get(row.item_key)
                if known is not None:
                    if row.title_in_text:
                        row = replace(
                            row, text=strip_title(row.text, known.title), title_in_text=False
                        )
                    by_item.setdefault(known.item_key, []).append((row, True))
                continue
            title = row.printed_reference or row.text
            if not title:
                continue
            own = [item for item in live if same_person(item.team_member, row.member)]
            key: str | None = None
            ambiguous = False
            for pool in (own, live):
                if not pool:
                    continue
                key, ambiguous = best_title_match(
                    title,
                    [(item.item_key, item.title) for item in pool],
                    threshold=self._settings.match_threshold,
                )
                if key is not None or ambiguous:
                    break
            if key is not None:
                by_item.setdefault(key, []).append((row, False))
            elif ambiguous:
                counts["notebook_rows_ambiguous"] += 1
            elif row.printed_reference is None and row.section is not NotebookSection.OTHER:
                if row.section is NotebookSection.NOTES and not looks_like_action(row.text):
                    counts["notes_rows_skipped"] += 1
                else:
                    new.append(row)
        return by_item, new

    def _units(
        self, standup: _Standup
    ) -> list[tuple[str, Callable[[_Standup, Counter[str], Counter[str], bool], list[Any]]]]:
        units: list[
            tuple[str, Callable[[_Standup, Counter[str], Counter[str], bool], list[Any]]]
        ] = [(item.item_key, self._item_unit(item)) for item in standup.live]
        units.append((_NOTEBOOK_NEW, self._notebook_new))
        if standup.transcript is not None:
            members = sorted({item.team_member for item in standup.live if item.team_member})
            for member in members:
                if member_spans(standup.transcript, member):
                    units.append(
                        (f"{_MEMBER}{normalise_title(member)[:56]}", self._member_unit(member))
                    )
        return units

    # --- one item -------------------------------------------------------------------------

    def _item_unit(
        self, item: StandupItem
    ) -> Callable[[_Standup, Counter[str], Counter[str], bool], list[Any]]:
        def work(
            standup: _Standup, calls: Counter[str], counts: Counter[str], last: bool
        ) -> list[Any]:
            return self._item(standup, item, calls, counts, last)

        return work

    def _judge(
        self, request: JudgeRequest, calls: Counter[str], counts: Counter[str]
    ) -> Mapping[str, object]:
        calls["calls"] += 1
        try:
            result = self._model.judge(request)
        except LocalModelUnavailable:
            if not self._model.available(fresh=True):
                raise _PassEnded from None
            counts["judge_call_failed"] += 1
            raise _BadAnswer from None
        except LocalModelBadOutput:
            counts["judge_bad_output"] += 1
            raise _BadAnswer from None
        counts["judgements"] += 1
        return result.output

    def _item(
        self,
        standup: _Standup,
        item: StandupItem,
        calls: Counter[str],
        counts: Counter[str],
        last: bool,
    ) -> list[SignalDraft]:
        """The item's evidence, cheapest first, and the signals it supports.

        On the last attempt a judge that keeps failing is given up on, stage by
        stage: what the other stages found stands (a transcript judgement survives a
        mail judge that gave up), and with nothing else the item gets no signal: a
        judge that gave up is never evidence that the item went unaddressed.
        """
        evidence: list[Evidence] = []
        rows = [
            (row, keyed)
            for row, keyed in standup.rows_by_item.get(item.item_key, [])
            if row.done or row.blocked or row.cancel or row.text
        ]
        evidence.extend(_row_evidence(standup, row) for row, _ in rows)
        judged = self._judged(item)
        gave_up = False
        judgement: ItemJudgement | None = None
        ranked = standup.chunks.get(item.item_key)
        if standup.transcript is not None and standup.transcript_id and ranked is not None:
            try:
                judgement = self._transcript(standup, item, judged, ranked, calls, counts)
            except _BadAnswer:
                if not last:
                    raise
                gave_up = True
        mentioned = judgement is not None and judgement.mentioned
        if judgement is not None and judgement.mentioned and judgement.segment:
            evidence.append(_span_evidence(standup, judgement))
        mail: list[tuple[str, str, str | None]] = []
        try:
            mail = self._mail(standup, item, judged, calls, counts)
        except _BadAnswer:
            if not last:
                raise
            gave_up = True
        gists = [gist for _, _, gist in mail]
        evidence.extend(
            Evidence(EvidenceKind.MESSAGE, message_id, {"project_id": project}, gist)
            for message_id, project, gist in mail
        )
        addressed = bool(evidence)
        if gave_up:
            counts["judge_gave_up"] += 1
            if not addressed:
                return []
        evidence.extend(self._prior(standup, item))
        drafts: list[SignalDraft] = []
        listed = [entry.as_dict() for entry in evidence[:MAX_EVIDENCE]]
        if addressed:
            status, update, blocker = _combine(
                standup.on, [row for row, _ in rows], judgement, gists
            )
            judge_confidence = judgement.confidence if judgement is not None and mentioned else None
            if any(keyed for _, keyed in rows):
                confidence = Confidence.NOTEBOOK_CONFIRMED
            elif judge_confidence is Confidence.JUDGE_HIGH:
                confidence = Confidence.JUDGE_HIGH
            elif rows:
                confidence = Confidence.NOTEBOOK_TITLE_MATCH
            else:
                confidence = judge_confidence or Confidence.JUDGE_LOW
            drafts.append(
                SignalDraft(
                    subject_key=item.item_key,
                    item_key=item.item_key,
                    signal_kind=SignalKind.ITEM_UPDATE.value,
                    confidence=confidence.value,
                    evidence=listed,
                    suggested_status=status.value if status is not None else None,
                    draft_update=update,
                    blocker=blocker,
                )
            )
        else:
            counts["items_unaddressed"] += 1
            drafts.append(
                SignalDraft(
                    subject_key=item.item_key,
                    item_key=item.item_key,
                    signal_kind=SignalKind.UNADDRESSED.value,
                    confidence=Confidence.JUDGE_LOW.value,
                    evidence=listed,
                )
            )
        if _is_tbd(item.project_label):
            suggestion = self._project_for(standup, item, rows, mail)
            if suggestion is not None:
                label, cited, strength = suggestion
                drafts.append(
                    SignalDraft(
                        subject_key=item.item_key,
                        item_key=item.item_key,
                        signal_kind=SignalKind.PROJECT_SUGGESTION.value,
                        confidence=strength.value,
                        evidence=[cited.as_dict()],
                        project_suggestion=label,
                    )
                )
        return drafts

    @staticmethod
    def _judged(item: StandupItem) -> JudgedItem:
        return JudgedItem(
            item_key=item.item_key,
            title=item.title,
            team_member=item.team_member,
            status=item.status.value,
            latest_update=item.latest_update,
            blocker=item.blocker,
        )

    def _transcript(
        self,
        standup: _Standup,
        item: StandupItem,
        judged: JudgedItem,
        scored: Sequence[_ChunkScore],
        calls: Counter[str],
        counts: Counter[str],
    ) -> ItemJudgement | None:
        """The item against its nearest transcript segments (its member's span, when the
        transcript names the member; else the whole transcript's nearest)."""
        text = standup.transcript or ""
        spans = member_spans(text, item.team_member)
        segments: list[Segment] = []
        for chunk in scored:
            start, end = _chars(chunk.locator)
            if spans and not overlaps(spans, start, end):
                continue
            segment = _segment(text, chunk.locator, chunk.text_digest, f"S{len(segments) + 1}")
            if segment is None:
                counts["stale_chunks_dropped"] += 1
                continue
            segments.append(segment)
            if len(segments) >= TOP_SEGMENTS:
                break
        if not segments:
            counts["items_without_segments"] += 1
            return None
        output = self._judge(
            JudgeRequest(
                task=ITEM_JUDGE_TASK,
                prompt_version=ITEM_PROMPT_VERSION,
                system=item_judge_system_prompt(standup.on),
                user=item_judge_user_prompt(judged, segments),
                json_schema=None,
                max_input_chars=MAX_PROMPT_CHARS,
            ),
            calls,
            counts,
        )
        judgement = read_item_judgement(output, segments, standup.on)
        if judgement is None:
            counts["judge_bad_output"] += 1
            raise _BadAnswer
        if judgement.range_rejected:
            counts["unknown_range_dropped"] += 1
        if judgement.mentioned:
            counts["transcript_mentions"] += 1
        return judgement

    def _mail(
        self,
        standup: _Standup,
        item: StandupItem,
        judged: JudgedItem,
        calls: Counter[str],
        counts: Counter[str],
    ) -> list[tuple[str, str, str | None]]:
        """Relevant linked mail since the previous snapshot: `(message_id, project_id, gist)`."""
        picks = standup.mail.get(item.item_key, [])
        if not picks:
            return []
        with self._sessions() as session:
            texts = {
                message_id: session.store.message_text(standup.owner, message_id)
                for message_id, _ in picks
            }
        found: list[tuple[str, str, str | None]] = []
        for message_id, project in picks:
            text = texts.get(message_id)
            if text is None:
                continue
            subject, body = text
            output = self._judge(
                JudgeRequest(
                    task=MAIL_JUDGE_TASK,
                    prompt_version=MAIL_PROMPT_VERSION,
                    system=mail_judge_system_prompt(),
                    user=mail_judge_user_prompt(judged, subject, clean_mail_text(body or "")),
                    json_schema=None,
                    max_input_chars=MAX_PROMPT_CHARS,
                ),
                calls,
                counts,
            )
            answer = read_mail_judgement(output)
            if answer is None:
                counts["judge_bad_output"] += 1
                raise _BadAnswer
            if answer.relevant:
                counts["mail_relevant"] += 1
                found.append((message_id, project, answer.gist))
        return found

    def _prior(self, standup: _Standup, item: StandupItem) -> list[Evidence]:
        """Cite-only context: the previous export's update and the nearest earlier note."""
        cited: list[Evidence] = []
        before = standup.prior.get(item.item_key)
        if (
            before is not None
            and before.latest_update
            and before.latest_update != item.latest_update
            and standup.previous is not None
        ):
            cited.append(
                Evidence(
                    EvidenceKind.PRIOR_UPDATE,
                    standup.previous.snapshot_id,
                    {"as_of_date": standup.previous.as_of_date.isoformat()},
                    excerpt(before.latest_update),
                )
            )
        hit = standup.earlier.get(item.item_key)
        if hit is not None and hit.score >= self._settings.prior_min_score:
            locator: dict[str, object] = {"source_kind": hit.source_kind}
            if hit.locator and "start_seconds" in hit.locator:
                locator["start_seconds"] = hit.locator["start_seconds"]
                locator["end_seconds"] = hit.locator.get("end_seconds")
            cited.append(Evidence(EvidenceKind.PRIOR_UPDATE, hit.source_id, locator))
        return cited

    def _project_for(
        self,
        standup: _Standup,
        item: StandupItem,
        rows: Sequence[tuple[NotebookRow, bool]],
        mail: Sequence[tuple[str, str, str | None]],
    ) -> tuple[str, Evidence, Confidence] | None:
        """A list Project label for a `TBD` item, the evidence naming it and its strength."""
        vocabulary = self._settings.vocabulary
        for row, keyed in rows:
            label = vocabulary.label_of(row.text, row.printed_reference)
            if label is not None:
                strength = (
                    Confidence.NOTEBOOK_CONFIRMED if keyed else Confidence.NOTEBOOK_TITLE_MATCH
                )
                return label, _row_evidence(standup, row), strength
        by_project = {
            project: label for label, ids in standup.label_projects.items() for project in ids
        }
        for message_id, project, gist in mail:
            if project in by_project:
                return (
                    by_project[project],
                    Evidence(EvidenceKind.MESSAGE, message_id, {"project_id": project}, gist),
                    Confidence.JUDGE_MEDIUM,
                )
        label = vocabulary.label_of(item.title, item.latest_update, item.blocker)
        if label is not None:
            return (
                label,
                Evidence(
                    EvidenceKind.PRIOR_UPDATE,
                    standup.snapshot.snapshot_id,
                    {"item_key": item.item_key, "field": "title"},
                    excerpt(item.title),
                ),
                Confidence.JUDGE_LOW,
            )
        return None

    # --- new items ------------------------------------------------------------------------

    def _member_of(self, standup: _Standup, name: str | None) -> str | None:
        """The list's own spelling of a person the notebook or transcript names."""
        if not name:
            return None
        for item in standup.live:
            if same_person(item.team_member, name):
                return item.team_member
        return name

    def _matches_live(self, standup: _Standup, title: str) -> bool:
        return any(
            title_match_score(title, item.title) >= self._settings.match_threshold
            for item in standup.live
        )

    def _notebook_new(
        self, standup: _Standup, calls: Counter[str], counts: Counter[str], last: bool
    ) -> list[SignalDraft]:
        drafts: dict[str, SignalDraft] = {}
        for row in standup.new_rows:
            title = row.text or ""
            if not title or self._matches_live(standup, title):
                continue
            subject = subject_of_new(title)
            evidence = _row_evidence(standup, row)
            drafts.setdefault(
                subject,
                SignalDraft(
                    subject_key=subject,
                    item_key=None,
                    signal_kind=SignalKind.NEW_ITEM.value,
                    confidence=Confidence.NOTEBOOK_CONFIRMED.value,
                    evidence=[evidence.as_dict()],
                    draft_row=draft_row(
                        title=title,
                        team_member=self._member_of(standup, row.member),
                        project=self._settings.vocabulary.label_of(title),
                        meeting_date=standup.on,
                        source=(
                            f"My PA standup notebook {standup.on.isoformat()} | "
                            f"{_meeting_citation(standup.meeting)} | notebook {row.locator}"
                        ),
                    ).as_dict(),
                ),
            )
        counts["new_items_notebook"] += len(drafts)
        return list(drafts.values())

    def _member_unit(
        self, member: str
    ) -> Callable[[_Standup, Counter[str], Counter[str], bool], list[Any]]:
        def work(
            standup: _Standup, calls: Counter[str], counts: Counter[str], last: bool
        ) -> list[Any]:
            return self._member_new(standup, member, calls, counts, last)

        return work

    def _member_new(
        self,
        standup: _Standup,
        member: str,
        calls: Counter[str],
        counts: Counter[str],
        last: bool,
    ) -> list[SignalDraft]:
        """New action items in one member's transcript span that match no live item."""
        text = standup.transcript or ""
        spans = member_spans(text, member)
        segments: list[Segment] = []
        used = 0
        for chunk_text, locator in chunk_transcript(text):
            start, end = _chars(locator)
            if not overlaps(spans, start, end):
                continue
            segment = _segment(text, locator, None, f"S{len(segments) + 1}")
            if segment is None:
                continue
            used += min(len(chunk_text), MAX_SEGMENT_CHARS)
            if segments and used > _SPAN_CHARS:
                break
            segments.append(segment)
        if not segments:
            return []
        titles = [
            item.title or "" for item in standup.live if same_person(item.team_member, member)
        ]
        try:
            output = self._judge(
                JudgeRequest(
                    task=NEW_ITEMS_JUDGE_TASK,
                    prompt_version=NEW_ITEMS_PROMPT_VERSION,
                    system=new_items_system_prompt(),
                    user=new_items_user_prompt(member, titles, segments),
                    json_schema=None,
                    max_input_chars=MAX_PROMPT_CHARS,
                ),
                calls,
                counts,
            )
            answer = read_new_items(output, segments)
            if answer is None:
                counts["judge_bad_output"] += 1
                raise _BadAnswer
        except _BadAnswer:
            if not last:
                raise
            return []
        mentions, dropped = answer
        counts["unknown_range_dropped"] += dropped
        notebook_titles = [row.text or "" for row in standup.new_rows]
        drafts: list[SignalDraft] = []
        for mention in mentions:
            if self._matches_live(standup, mention.title) or any(
                title_match_score(mention.title, other) >= self._settings.match_threshold
                for other in notebook_titles
            ):
                continue
            start, end = mention.quote
            source = (
                f"My PA standup {standup.on.isoformat()} | "
                f"{_meeting_citation(standup.meeting)} | "
                f"transcript {format_seconds(start)}\u2013{format_seconds(end)}"
            )
            drafts.append(
                SignalDraft(
                    subject_key=subject_of_new(mention.title),
                    item_key=None,
                    signal_kind=SignalKind.NEW_ITEM.value,
                    confidence=Confidence.JUDGE_MEDIUM.value,
                    evidence=[
                        Evidence(
                            EvidenceKind.TRANSCRIPT_SPAN,
                            standup.transcript_id or "",
                            {"start_seconds": start, "end_seconds": end},
                            _quote(text, mention.segment, start, end),
                        ).as_dict()
                    ],
                    draft_row=draft_row(
                        title=mention.title,
                        team_member=member,
                        project=self._settings.vocabulary.label_of(mention.title),
                        meeting_date=standup.on,
                        source=source,
                    ).as_dict(),
                )
            )
        counts["new_items_transcript"] += len(drafts)
        return drafts


# --- helpers ---------------------------------------------------------------------------------


def _chars(locator: Mapping[str, object] | None) -> tuple[int, int]:
    start = (locator or {}).get("start_char")
    end = (locator or {}).get("end_char")
    if isinstance(start, int) and isinstance(end, int):
        return start, end
    return 0, 0


def _segment(
    text: str, locator: Mapping[str, object] | None, digest: str | None, label: str
) -> Segment | None:
    """A chunk's text from the stored transcript, checked against its indexed digest."""
    start, end = _chars(locator)
    seconds = (locator or {}).get("start_seconds"), (locator or {}).get("end_seconds")
    if end <= start or end > len(text) or not all(isinstance(value, int) for value in seconds):
        return None
    piece = text[start:end]
    if digest is not None and hashlib.sha256(piece.encode("utf-8")).hexdigest() != digest:
        return None
    first, last = seconds
    if not isinstance(first, int) or not isinstance(last, int):
        return None
    return Segment(label=label, start_seconds=first, end_seconds=last, text=piece)


def _quote(text: str, segment: Segment, start: int, end: int) -> str | None:
    """The lines of the segment whose stamps fall in the quoted range, as an excerpt."""
    kept: list[str] = []
    for line in segment.text.splitlines():
        stamp = _line_seconds(line)
        if stamp is None:
            if kept:
                kept.append(line)
            continue
        if start <= stamp <= end:
            kept.append(line)
        elif stamp > end:
            break
    del text
    return excerpt("\n".join(kept) or segment.text)


def _line_seconds(line: str) -> int | None:
    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    inside = stripped[1 : stripped.find("]")] if "]" in stripped else ""
    parts = inside.split(":")
    if not 2 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    numbers = [int(part) for part in parts]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    return numbers[0] * 60 + numbers[1]


def _row_evidence(standup: _Standup, row: NotebookRow) -> Evidence:
    flags = [
        name
        for name, on in (("done", row.done), ("blocked", row.blocked), ("cancel", row.cancel))
        if on
    ]
    locator: dict[str, object] = {"row": row.locator, "flags": flags}
    if row.confidence:
        locator["confidence"] = row.confidence
    return Evidence(
        EvidenceKind.NOTEBOOK_ROW,
        standup.notebook_name or "notebook",
        locator,
        excerpt(row.printed_reference or row.text),
    )


def _span_evidence(standup: _Standup, judgement: ItemJudgement) -> Evidence:
    if judgement.segment is None or judgement.quote is None:  # pragma: no cover - a mention
        raise ValueError("a mentioned judgement carries its segment and quote")
    start, end = judgement.quote
    return Evidence(
        EvidenceKind.TRANSCRIPT_SPAN,
        standup.transcript_id or "",
        {
            "start_seconds": start,
            "end_seconds": end,
            "range": f"{format_seconds(start)}\u2013{format_seconds(end)}",
        },
        _quote(standup.transcript or "", judgement.segment, start, end),
    )


def _combine(
    on: date,
    rows: Sequence[NotebookRow],
    judgement: ItemJudgement | None,
    gists: Sequence[str | None],
) -> tuple[StatusHint | None, str | None, str | None]:
    """Suggested status, update and blocker: the notebook's flags first, then the judge."""
    status: StatusHint | None = None
    if any(row.cancel or row.done for row in rows):
        status = StatusHint.CLOSED
    elif any(row.blocked for row in rows):
        status = StatusHint.BLOCKED
    mentioned = judgement is not None and judgement.mentioned
    if status is None and mentioned and judgement is not None:
        status = judgement.status_hint
    ink = next((row.text for row in rows if row.text), None)
    update = judgement.update_text if mentioned and judgement is not None else None
    if update is None and ink:
        update = update_line(on, ink)
    if update is None and any(row.cancel for row in rows):
        update = update_line(on, "Cancelled in the standup notebook.")
    if update is None and any(row.done for row in rows):
        update = update_line(on, "Marked done in the standup notebook.")
    if update is None:
        gist = next((gist for gist in gists if gist), None)
        update = update_line(on, f"Mail: {gist}") if gist else None
    blocker = judgement.blocker if mentioned and judgement is not None else None
    if blocker is None and any(row.blocked for row in rows) and ink:
        blocker = excerpt(ink, 200)
    return status, update, blocker


# --- the reads ---------------------------------------------------------------------------------


type ReadSessions = Callable[[], AbstractContextManager[SignalStore]]

#: A pack cursor: the run it pages and the last unit's sort key (section, list row,
#: subject digest). `k1` is the cursor format's version.
_CURSOR: Final = re.compile(
    r"\Ak1\.(?P<run>[a-z]{2,8}_[A-Za-z0-9]{1,48})\.(?P<rank>[0-2])\.(?P<row>\d{1,7})"
    r"\.(?P<digest>[0-9a-f]{12})\Z"
)
#: The sort rank of each pack section.
_RANKS: Final[Mapping[str, int]] = {"items": 0, "new_items": 1, "unaddressed": 2}
_NO_ROW: Final = 9_999_999

type _UnitKey = tuple[int, int, str]


def _cursor_key(cursor: str | None) -> tuple[str, _UnitKey] | None:
    """The run and sort key a cursor names; `invalid_request` when it is no cursor."""
    if cursor is None:
        return None
    matched = _CURSOR.match(cursor)
    if matched is None:
        raise InvalidRequestError(SafeDetail.CURSOR)
    return matched["run"], (int(matched["rank"]), int(matched["row"]), matched["digest"])


def _cursor(run_id: str, key: _UnitKey) -> str:
    return f"k1.{run_id}.{key[0]}.{key[1]}.{key[2]}"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _meeting_header(meeting: _Meeting | None, meeting_id: str) -> dict[str, object]:
    if meeting is None:
        return {"meeting_id": meeting_id}
    on = meeting.start_at.astimezone(_zone(meeting.timezone_name)).date()
    return {
        "meeting_id": meeting.meeting_id,
        "title": excerpt(meeting.title, 120),
        "date": on.isoformat(),
    }


def _run_header(run: _Run) -> dict[str, object]:
    return {
        "run_id": run.run_id,
        "complete": run.state == "complete",
        "items_total": run.items_total,
        "items_read": run.items_done,
        "prompt_version": run.item_prompt_version,
        "judge_model": run.judge_model,
    }


def _resolve_run(
    store: SignalStore, principal_id: str, meeting_id: str
) -> tuple[_Run | None, _Meeting | None]:
    if meeting_id == "latest":
        run = store.latest_run(principal_id, None)
        return run, (store.meeting(principal_id, run.meeting_id) if run is not None else None)
    meeting = store.meeting(principal_id, meeting_id)
    if meeting is None:
        raise NotFoundError()
    return store.latest_run(principal_id, meeting_id), meeting


def _evidence_for_pack(evidence: object) -> list[object]:
    return list(evidence)[:PACK_EVIDENCE] if isinstance(evidence, list) else []


def pack_payload(
    sessions: ReadSessions,
    principal_id: str,
    *,
    meeting_id: str = "latest",
    team_member: str | None = None,
    project: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    now: datetime | None = None,
    entity_names: bool = True,
) -> dict[str, object]:
    """One page of a standup's update pack (module docstring).

    A cursor from another run than the one served now (a newer run completed
    between two pages) is refused with `conflict`: page again from the start.
    Each item and unaddressed entry on the page carries `member_entity` and
    `name_checks` (WP-ELR-2b), against the entity directory read once for this
    call (`now`: the directory's effective time, default the clock). With
    `entity_names` false (a caller who may not read entities) the directory is
    not read and every entry carries `null` and `[]`.
    """
    position = _cursor_key(cursor)
    with sessions() as store:
        run, meeting = _resolve_run(store, principal_id, meeting_id)
        if run is None:
            return {
                "meeting": {"meeting_id": meeting.meeting_id} if meeting is not None else None,
                "run": None,
                "items": [],
                "new_items": [],
                "unaddressed": [],
                "next_cursor": None,
            }
        if position is not None and position[0] != run.run_id:
            raise ConflictError(SafeDetail.CURSOR)
        snapshot = store.snapshot(principal_id, run.snapshot_id)
        items = {item.item_key: item for item in store.items(principal_id, run.snapshot_id)}
        signals = store.run_signals(principal_id, run.run_id)
        names = (
            NameCheckDirectory.build(*_directory_rows(store, principal_id, now))
            if entity_names
            else None
        )
    units = _pack_units(signals, items, team_member, project)
    header: dict[str, object] = {
        "meeting": _meeting_header(meeting, run.meeting_id),
        "snapshot": (
            {
                "snapshot_id": snapshot.snapshot_id,
                "list_name": snapshot.list_name,
                "as_of_date": snapshot.as_of_date.isoformat(),
            }
            if snapshot is not None
            else None
        ),
        "run": _run_header(run),
        "counts": dict(Counter(name for _, name, _ in units)),
    }
    reserved = len(json.dumps(header, default=str)) + 120
    sections, last = page_units(
        units,
        after=position[1] if position is not None else None,
        limit=limit,
        budget=MAX_PACK_PAGE_BYTES,
        reserved=reserved,
        enrich=lambda section, entry: _with_names(names, items, section, entry),
    )
    return {
        **header,
        "items": sections.get("items", []),
        "new_items": sections.get("new_items", []),
        "unaddressed": sections.get("unaddressed", []),
        "next_cursor": _cursor(run.run_id, last) if last is not None else None,
    }


def _pack_units(
    signals: Sequence[Mapping[str, Any]],
    items: Mapping[str, StandupItem],
    team_member: str | None,
    project: str | None,
) -> list[tuple[_UnitKey, str, Mapping[str, object]]]:
    """The pack's units with their sort keys: items (by list row), new-item drafts (by
    signal digest), the unaddressed (by list row). The name fields are added per
    page (`_with_names`)."""

    def wanted(member: str | None, label: str | None) -> bool:
        if team_member is not None and not same_person(member, team_member):
            return False
        return project is None or (label or "").strip().casefold() == project.strip().casefold()

    by_item: dict[str, dict[str, Mapping[str, Any]]] = {}
    units: list[tuple[_UnitKey, str, Mapping[str, object]]] = []
    for signal in signals:
        kind = signal["signal_kind"]
        if kind == SignalKind.NEW_ITEM.value:
            row = signal["draft_row"] or {}
            if wanted(row.get("team_member"), row.get("project")):
                units.append(
                    (
                        (_RANKS["new_items"], 0, _digest(str(signal["signal_id"]))),
                        "new_items",
                        {
                            "signal_id": signal["signal_id"],
                            "version": signal["version"],
                            "confidence": signal["confidence"],
                            "draft_row": row,
                            "evidence": _evidence_for_pack(signal["evidence"]),
                        },
                    )
                )
        elif signal["item_key"] is not None:
            by_item.setdefault(str(signal["item_key"]), {})[str(kind)] = signal
    for key, kinds in by_item.items():
        item = items.get(key)
        row_no = min(item.row_no, _NO_ROW) if item is not None else _NO_ROW
        member = item.team_member if item else None
        label = item.project_label if item else None
        suggestion = kinds.get(SignalKind.PROJECT_SUGGESTION.value)
        if not wanted(member, label) and not (
            suggestion is not None and wanted(member, str(suggestion["project_suggestion"]))
        ):
            continue
        current = (
            {
                "title": excerpt(item.title, 120),
                "team_member": member,
                "project": label,
                "status": item.status_label or item.status.value,
                "due_date": item.due_date.isoformat() if item.due_date else None,
            }
            if item is not None
            else {}
        )
        update = kinds.get(SignalKind.ITEM_UPDATE.value)
        if update is not None or suggestion is not None:
            entry: dict[str, object] = {"item_key": key, "current": current}
            if update is not None:
                entry.update(
                    {
                        "signal_id": update["signal_id"],
                        "version": update["version"],
                        "suggested_status": update["suggested_status"],
                        "draft_update": update["draft_update"],
                        "blocker": update["blocker"],
                        "confidence": update["confidence"],
                        "evidence": _evidence_for_pack(update["evidence"]),
                    }
                )
            if suggestion is not None:
                entry["project_suggestion"] = {
                    "signal_id": suggestion["signal_id"],
                    "version": suggestion["version"],
                    "project": suggestion["project_suggestion"],
                    "confidence": suggestion["confidence"],
                    "evidence": _evidence_for_pack(suggestion["evidence"]),
                }
            units.append(((_RANKS["items"], row_no, _digest(key)), "items", entry))
        left = kinds.get(SignalKind.UNADDRESSED.value)
        if left is not None:
            units.append(
                (
                    (_RANKS["unaddressed"], row_no, _digest(key)),
                    "unaddressed",
                    {
                        "item_key": key,
                        "team_member": member,
                        "signal_id": left["signal_id"],
                        "version": left["version"],
                    },
                )
            )
    return sorted(units, key=lambda unit: unit[0])


#: The entity reads (purpose `entity_read`) any one of whose grants admits a pack's
#: entity ids and display names (WP-ELR-2b): the directory read itself, and the
#: entity link read, which already answers display names.
ENTITY_NAME_READS: Final = (Capability.ENTITIES_GET, Capability.KNOWLEDGE_ENTITY_LINKS_READ)


def standup_entity_names_allowed(
    grants: frozenset[tuple[Capability, Purpose | None]] | None,
) -> bool:
    """Whether a pack may carry `member_entity` and `name_checks`: a local caller
    (`None`), or a remote one holding one of `ENTITY_NAME_READS` for a permitted
    purpose."""
    return grants is None or any(granted_purposes(read, grants) for read in ENTITY_NAME_READS)


def _directory_rows(
    store: SignalStore, principal_id: str, now: datetime | None
) -> tuple[Sequence[DirectoryEntry], datetime, frozenset[str]]:
    entries, excluded = store.name_check_directory(principal_id)
    return entries, now or utc_now(), excluded


#: The pack sections whose entries are list items (a new-item draft is not one).
_ITEM_SECTIONS: Final = frozenset({"items", "unaddressed"})


def _with_names(
    names: NameCheckDirectory | None,
    items: Mapping[str, StandupItem],
    section: str,
    entry: Mapping[str, object],
) -> Mapping[str, object]:
    """WP-ELR-2b: an item or unaddressed entry with its team member as an entity
    (exact rule, else `None`) and at most three name hints over its member, title,
    latest update and blocker (`domain.search.entity_name_checks`). Derived, never
    written anywhere. `names` is `None` for a caller who may not read entities.

    A new-item draft gets none: its title, member and update are the model's
    draft of a row nobody has written yet, so a spelling hint would check the
    draft, not the list, and the person rewrites it when adding the row anyway.
    """
    if section not in _ITEM_SECTIONS:
        return entry
    item = items.get(str(entry.get("item_key")))
    if names is None or item is None:
        return {**entry, "member_entity": None, "name_checks": []}
    member = names.member_entity(item.team_member)
    checks = names.checks(item.team_member, item.title, item.latest_update, item.blocker)
    return {
        **entry,
        "member_entity": member.payload() if member is not None else None,
        "name_checks": [check.payload() for check in checks],
    }


def list_payload(
    sessions: ReadSessions,
    principal_id: str,
    *,
    meeting_id: str = "latest",
    state: str | None = SignalState.NEW.value,
    signal_kind: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> dict[str, object]:
    """One page of a standup's stored signals, by signal id."""
    with sessions() as store:
        run, meeting = _resolve_run(store, principal_id, meeting_id)
        target = meeting.meeting_id if meeting is not None else None
        if target is None:
            return {"meeting": None, "signals": [], "next_cursor": None}
        page = store.list_signals(
            principal_id, target, state=state, signal_kind=signal_kind, limit=limit, cursor=cursor
        )
    del run
    return {"meeting": _meeting_header(meeting, target), **page}


def review_payload(
    sessions: ReadSessions,
    principal_id: str,
    reviews: Sequence[Mapping[str, object]],
    *,
    origin: str,
    at: datetime,
) -> dict[str, object]:
    """Apply or dismiss each signal; one outcome per review."""
    with sessions() as store:
        return {"reviews": store.review(principal_id, reviews, origin=origin, at=at)}
