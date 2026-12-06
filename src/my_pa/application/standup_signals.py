"""WP-SUS-2: standup update packs -- the signal pass, the pack, the list and the review.

**The pass** (`StandupSignalPass.sweep`) runs on the cycles plane after the vector
index pass. It finds standups that need a pack: a standup Meeting (of the
configured series, or one a list snapshot was linked to) in the lookback window
with a current transcript and/or a notebook transcription, and a list snapshot
(the one linked to the Meeting, else the newest dated on or before it). One run per
idempotency key (Meeting, snapshot, transcript and notebook versions, rule, prompt
and model versions): a new transcript, a new notebook or a new prompt is a new run.

For each live item (status not `closed`) of the snapshot, cheapest first:

a. **Notebook** (no model): the transcription's row with the item's key, else a
   handwritten row whose title is the item's (`title_match_score` at or above
   `match_threshold`, the item's own member's rows first). `DONE` suggests
   `closed`, `BLOCKED` `blocked`, `CANCEL` `closed`; ink text becomes the update.
b. **Transcript**: the item's stored vectors (index kind `standup_item`) rank the
   transcript's stored chunks (`nearest_chunks`), kept to the item member's span
   when the transcript names its speakers or has person sections; the nearest
   `TOP_SEGMENTS` are shown to the judge (`ITEM_PROMPT_VERSION`). A quote outside
   the segments shown is dropped (`unknown_range_dropped`).
c. **Mail**: messages since the previous snapshot's date linked to the item's
   Project(s) by the semantic constraint sweep's own links (conversation or
   participant), ranked by the item's vectors (`nearest_among`); those at or above
   `mail_min_score`, at most `max_mail_per_item`, are shown to the judge
   (`MAIL_PROMPT_VERSION`), which answers relevant and a one-line gist.
d. **Prior** (cite only): the item's Latest Update in the previous snapshot, when it
   differs, and the nearest earlier meeting note or transcript chunk.

An item with notebook, transcript or mail evidence gets one `item_update` signal;
one with none gets an `unaddressed` signal (prior citations do not count as
evidence that it was addressed). An item whose Project is `TBD` gets a
`project_suggestion` from the strongest evidence that names one (a notebook row's
project code, the Project the relevant mail is linked to, the item's own words),
through the configured project vocabulary. Handwritten notebook rows and, per
member span, the transcript's new action items (`NEW_ITEMS_PROMPT_VERSION`) that
match no live item become `new_item` drafts of a whole row.

**Budget and the sleeping Mac.** At most `max_items` items and `max_seconds` per
pass. The model unreachable before the pass is `skipped_unavailable`; a failed
call ends the pass (`model_unavailable`) only when a fresh probe also fails, and
the unit being read is not marked, so the next pass resumes there. A failed call
while the probe answers, or an unreadable answer, is counted and the unit is read
again later, up to `MAX_BAD_OUTPUT_ATTEMPTS`; then it is finished with the evidence
it has. Each unit's signals and progress are one transaction.

**The reads.** `pack_payload` builds one page of the update pack of a Meeting's
latest run (items with something to say, new-item drafts, the unaddressed list)
under `MAX_PACK_PAGE_BYTES`; `list_payload` pages the stored signals;
`review_payload` applies or dismisses signals, compare-and-swap on their version.

Counts are closed names and integers; nothing here logs, and no mail, transcript
or notebook text leaves except into the signals a person reviews.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from my_pa.application.errors import InvalidRequestError, NotFoundError, SafeDetail
from my_pa.contracts.local_model import (
    JudgeRequest,
    LocalModelBadOutput,
    LocalModelPort,
    LocalModelUnavailable,
)
from my_pa.contracts.ports import FileWorkspaceEntry, FileWorkspaceStore
from my_pa.domain.common.time import utc_now
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.versions import EntryKind
from my_pa.domain.meeting.standup_list import SnapshotSummary, StandupItem, StandupStatus
from my_pa.domain.meeting.standup_notebook import (
    MAX_NOTEBOOK_CHARS,
    NOTEBOOK_PARSER_VERSION,
    NotebookRow,
    NotebookSection,
    ProjectVocabulary,
    is_notebook_transcription_name,
    normalise_title,
    parse_notebook,
    same_person,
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
    def run_signals(self, principal_id: str, run_id: str) -> list[dict[str, object]]: ...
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

    def current_versions(
        self, principal_id: str, kind: SemanticSourceKind, source_ids: Sequence[str]
    ) -> dict[str, str]: ...
    def source_vectors(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_id: str,
        source_version: str,
        *,
        model: str,
    ) -> list[tuple[float, ...]]: ...
    def nearest_chunks(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        kind: SemanticSourceKind,
        source_id: str,
    ) -> Sequence[_ChunkScore]: ...
    def nearest_among(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        model: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        include_derived: bool = False,
    ) -> Sequence[_SourceScore]: ...
    def nearest(
        self,
        principal_id: str,
        query_vector: Sequence[float],
        *,
        model: str,
        source_kinds: Sequence[SemanticSourceKind],
        to_utc: datetime | None = None,
        limit: int = 10,
        best_per_source: bool = False,
    ) -> Sequence[_Hit]: ...


class SignalSession(Protocol):
    """One transaction: the signal store and the index over one connection."""

    @property
    def store(self) -> SignalStore: ...

    @property
    def index(self) -> SignalIndex: ...


type Sessions = Callable[[], AbstractContextManager[SignalSession]]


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
    notebook: tuple[NotebookRow, ...]
    notebook_name: str | None
    rows_by_item: dict[str, list[NotebookRow]]
    new_rows: list[NotebookRow]
    prior: dict[str, StandupItem]
    vectors: dict[str, list[tuple[float, ...]]]
    mail_since: datetime
    labels: dict[str, tuple[str, str | None]]
    label_projects: dict[str, list[str]]
    self_addresses: tuple[str, ...]
    mail_cache: dict[tuple[str, ...], list[tuple[str, str]]] = field(default_factory=dict)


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
        if not self._model.available():
            counts["skipped_unavailable"] += 1
            return self._report(counts)
        deadline = self._monotonic() + self._settings.max_seconds
        budget = [self._settings.max_items]
        try:
            for meeting in meetings:
                if budget[0] <= 0 or self._monotonic() >= deadline:
                    counts["budget_exhausted"] += 1
                    break
                self._standup(principal_id, meeting, now, deadline, budget, counts)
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
            ],
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode()).hexdigest()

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
        notebook = self._notebook(on, counts)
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
        standup = self._prepare(principal_id, meeting, on, snapshot, previous, notebook, now)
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
        """`(sha256, text, file name)` of the standup's notebook transcription, if any."""
        try:
            store = self._files(self._settings.workspace_id)
        except LookupError:
            counts["notebook_workspace_unavailable"] += 1
            return None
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
            except FilesRefusal:
                continue
            except Exception:
                counts["notebook_read_failed"] += 1
                return None
        if not found:
            return None
        newest = max(found, key=lambda entry: (entry.mtime_ns, entry.name))
        try:
            observed = store.stat(newest.path, include_sha256=True)
            if observed.sha256 is None or (observed.size or 0) > MAX_NOTEBOOK_CHARS * 4:
                counts["notebook_read_failed"] += 1
                return None
            reader = store.open_download(observed.path, expected_version=observed.version)
            try:
                data = b"".join(reader.read_range(0, reader.size))
            finally:
                reader.close()
        except Exception:
            counts["notebook_read_failed"] += 1
            return None
        if hashlib.sha256(data).hexdigest() != observed.sha256:
            counts["notebook_read_failed"] += 1
            return None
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
        now: datetime,
    ) -> _Standup:
        with self._sessions() as session:
            store, index = session.store, session.index
            items = store.items(principal_id, snapshot.snapshot_id)
            prior = (
                {item.item_key: item for item in store.items(principal_id, previous.snapshot_id)}
                if previous is not None
                else {}
            )
            transcript = (
                store.transcript_text(principal_id, meeting.transcript_id)
                if meeting.transcript_id
                else None
            )
            labels = store.project_labels(principal_id)
            own = store.self_addresses(principal_id)
            live = [item for item in items if item.status is not StandupStatus.CLOSED]
            ids = [f"{snapshot.list_name}:{item.item_key}" for item in live]
            versions = index.current_versions(principal_id, SemanticSourceKind.STANDUP_ITEM, ids)
            vectors = {
                item.item_key: index.source_vectors(
                    principal_id,
                    SemanticSourceKind.STANDUP_ITEM,
                    source_id,
                    versions[source_id],
                    model=self._embed_model,
                )
                for item, source_id in zip(live, ids, strict=True)
                if source_id in versions
            }
        rows = parse_notebook(notebook[1]) if notebook else ()
        rows_by_item, new_rows = self._match_rows(rows, live)
        since_day = previous.as_of_date if previous is not None else on - timedelta(days=7)
        zone = _zone(meeting.timezone_name)
        return _Standup(
            owner=principal_id,
            meeting=meeting,
            on=on,
            snapshot=snapshot,
            previous=previous,
            live=live,
            transcript_id=meeting.transcript_id if transcript is not None else None,
            transcript=transcript,
            notebook=rows,
            notebook_name=notebook[2] if notebook else None,
            rows_by_item=rows_by_item,
            new_rows=new_rows,
            prior=prior,
            vectors=vectors,
            mail_since=datetime.combine(since_day, day_time(0), tzinfo=zone).astimezone(UTC),
            labels=labels,
            label_projects=self._label_projects(labels),
            self_addresses=own,
        )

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
        self, rows: Sequence[NotebookRow], live: Sequence[StandupItem]
    ) -> tuple[dict[str, list[NotebookRow]], list[NotebookRow]]:
        """Keyed rows by item; keyless rows by best title match, else new candidates."""
        by_item: dict[str, list[NotebookRow]] = {}
        new: list[NotebookRow] = []
        keys = {item.item_key for item in live}
        for row in rows:
            if row.item_key is not None:
                if row.item_key in keys:
                    by_item.setdefault(row.item_key, []).append(row)
                continue
            title = row.printed_reference or row.text
            if not title:
                continue
            own = [item for item in live if same_person(item.team_member, row.member)]
            best: tuple[float, str] | None = None
            for pool in (own, live):
                for item in pool:
                    score = title_match_score(title, item.title)
                    if score >= self._settings.match_threshold and (
                        best is None or score > best[0]
                    ):
                        best = (score, item.item_key)
                if best is not None:
                    break
            if best is not None:
                by_item.setdefault(best[1], []).append(row)
            elif row.printed_reference is None and row.section is not NotebookSection.OTHER:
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
        """The item's evidence, cheapest first, and the signals it supports."""
        evidence: list[Evidence] = []
        rows = [
            row
            for row in standup.rows_by_item.get(item.item_key, [])
            if row.done or row.blocked or row.cancel or row.text
        ]
        for row in rows:
            evidence.append(_row_evidence(standup, row))
        judged = self._judged(item)
        vectors = standup.vectors.get(item.item_key, [])
        judgement: ItemJudgement | None = None
        try:
            if standup.transcript is not None and standup.transcript_id and vectors:
                judgement = self._transcript(standup, item, judged, vectors, calls, counts)
                if judgement is not None and judgement.mentioned and judgement.segment:
                    evidence.append(_span_evidence(standup, judgement))
            mail = self._mail(standup, item, judged, vectors, calls, counts) if vectors else []
        except _BadAnswer:
            if not last:
                raise
            counts["items_finished_after_bad_output"] += 1
            judgement, mail = None, []
        gists = [gist for _, _, gist in mail]
        evidence.extend(
            Evidence(EvidenceKind.MESSAGE, message_id, {"project_id": project}, gist)
            for message_id, project, gist in mail
        )
        addressed = bool(evidence)
        evidence.extend(self._prior(standup, item, vectors))
        drafts: list[SignalDraft] = []
        listed = [entry.as_dict() for entry in evidence[:MAX_EVIDENCE]]
        if addressed:
            status, update, blocker = _combine(standup.on, rows, judgement, gists)
            confidence = (
                Confidence.NOTEBOOK_CONFIRMED
                if rows
                else judgement.confidence
                if judgement is not None and judgement.mentioned
                else Confidence.JUDGE_LOW
            )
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
                label, cited = suggestion
                drafts.append(
                    SignalDraft(
                        subject_key=item.item_key,
                        item_key=item.item_key,
                        signal_kind=SignalKind.PROJECT_SUGGESTION.value,
                        confidence=(
                            Confidence.NOTEBOOK_CONFIRMED
                            if cited.kind is EvidenceKind.NOTEBOOK_ROW
                            else Confidence.JUDGE_MEDIUM
                            if cited.kind is EvidenceKind.MESSAGE
                            else Confidence.JUDGE_LOW
                        ).value,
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
        vectors: Sequence[Sequence[float]],
        calls: Counter[str],
        counts: Counter[str],
    ) -> ItemJudgement | None:
        """The item against its nearest transcript segments (its member's span first)."""
        text = standup.transcript or ""
        with self._sessions() as session:
            scored = list(
                session.index.nearest_chunks(
                    standup.owner,
                    vectors,
                    model=self._embed_model,
                    kind=SemanticSourceKind.MEETING_TRANSCRIPT,
                    source_id=standup.transcript_id or "",
                )
            )
        spans = member_spans(text, item.team_member)
        segments: list[Segment] = []
        for chunk in scored:
            segment = _segment(text, chunk.locator, chunk.text_digest, f"S{len(segments) + 1}")
            if segment is None:
                counts["stale_chunks_dropped"] += 1
                continue
            start, end = _chars(chunk.locator)
            if spans and not overlaps(spans, start, end):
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
        vectors: Sequence[Sequence[float]],
        calls: Counter[str],
        counts: Counter[str],
    ) -> list[tuple[str, str, str | None]]:
        """Relevant linked mail since the previous snapshot: `(message_id, project_id, gist)`."""
        label = None if _is_tbd(item.project_label) else (item.project_label or "").strip()
        projects = tuple(
            sorted(
                {
                    project
                    for name, ids in standup.label_projects.items()
                    if label is None or name.casefold() == label.casefold()
                    for project in ids
                }
            )
        )
        if not projects or not standup.self_addresses:
            return []
        with self._sessions() as session:
            if projects not in standup.mail_cache:
                standup.mail_cache[projects] = session.store.linked_messages(
                    standup.owner,
                    projects,
                    since=standup.mail_since,
                    until=standup.meeting.start_at,
                    as_of=standup.meeting.start_at,
                    exclude_addresses=standup.self_addresses,
                )
            linked = standup.mail_cache[projects]
            project_of: dict[str, str] = {}
            for message_id, project in linked:
                project_of.setdefault(message_id, project)
            if not project_of:
                return []
            hits = [
                hit
                for hit in session.index.nearest_among(
                    standup.owner,
                    vectors,
                    model=self._embed_model,
                    kind=SemanticSourceKind.COMMUNICATION_MESSAGE,
                    source_ids=sorted(project_of),
                )
                if hit.score >= self._settings.mail_min_score
            ][: self._settings.max_mail_per_item]
            texts = {
                hit.source_id: session.store.message_text(standup.owner, hit.source_id)
                for hit in hits
            }
        found: list[tuple[str, str, str | None]] = []
        for hit in hits:
            text = texts.get(hit.source_id)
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
                found.append((hit.source_id, project_of[hit.source_id], answer.gist))
        return found

    def _prior(
        self, standup: _Standup, item: StandupItem, vectors: Sequence[Sequence[float]]
    ) -> list[Evidence]:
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
        if vectors:
            with self._sessions() as session:
                hits = session.index.nearest(
                    standup.owner,
                    vectors[0],
                    model=self._embed_model,
                    source_kinds=(
                        SemanticSourceKind.MEETING_NOTE,
                        SemanticSourceKind.MEETING_TRANSCRIPT,
                    ),
                    to_utc=standup.meeting.start_at,
                    limit=1,
                    best_per_source=True,
                )
            for hit in hits:
                if hit.score >= self._settings.prior_min_score:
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
        rows: Sequence[NotebookRow],
        mail: Sequence[tuple[str, str, str | None]],
    ) -> tuple[str, Evidence] | None:
        """A list Project label for a `TBD` item, and the evidence that names it."""
        vocabulary = self._settings.vocabulary
        for row in rows:
            label = vocabulary.label_of(row.text, row.printed_reference)
            if label is not None:
                return label, _row_evidence(standup, row)
        by_project = {
            project: label for label, ids in standup.label_projects.items() for project in ids
        }
        for message_id, project, gist in mail:
            if project in by_project:
                return by_project[project], Evidence(
                    EvidenceKind.MESSAGE, message_id, {"project_id": project}, gist
                )
        label = vocabulary.label_of(item.title, item.latest_update, item.blocker)
        if label is not None:
            return label, Evidence(
                EvidenceKind.PRIOR_UPDATE,
                standup.snapshot.snapshot_id,
                {"item_key": item.item_key, "field": "title"},
                excerpt(item.title),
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
                            f"{standup.meeting.meeting_id} | notebook {row.locator}"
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
                f"My PA standup {standup.on.isoformat()} | {standup.meeting.meeting_id} | "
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

_CURSOR_PREFIX: Final = "o"


def _offset(cursor: str | None) -> int:
    if cursor is None:
        return 0
    digits = cursor[len(_CURSOR_PREFIX) :] if cursor.startswith(_CURSOR_PREFIX) else ""
    if not digits.isdigit() or len(digits) > 6:
        raise InvalidRequestError(SafeDetail.CURSOR)
    return int(digits)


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
) -> dict[str, object]:
    """One page of a standup's update pack (module docstring)."""
    offset = _offset(cursor)
    with sessions() as store:
        run, meeting = _resolve_run(store, principal_id, meeting_id)
        if run is None:
            return {
                "meeting": _meeting_header(meeting, meeting_id) if meeting else None,
                "run": None,
                "items": [],
                "new_items": [],
                "unaddressed": [],
                "next_cursor": None,
            }
        snapshot = store.snapshot(principal_id, run.snapshot_id)
        items = {item.item_key: item for item in store.items(principal_id, run.snapshot_id)}
        signals = store.run_signals(principal_id, run.run_id)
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
        "counts": dict(Counter(name for name, _ in units)),
    }
    reserved = len(json.dumps(header, default=str)) + 80
    sections, after = page_units(
        units, offset=offset, limit=limit, budget=MAX_PACK_PAGE_BYTES, reserved=reserved
    )
    return {
        **header,
        "items": sections.get("items", []),
        "new_items": sections.get("new_items", []),
        "unaddressed": sections.get("unaddressed", []),
        "next_cursor": f"{_CURSOR_PREFIX}{after}" if after is not None else None,
    }


def _pack_units(
    signals: Sequence[Mapping[str, Any]],
    items: Mapping[str, StandupItem],
    team_member: str | None,
    project: str | None,
) -> list[tuple[str, Mapping[str, object]]]:
    """The pack's units in order: items (by list row), new-item drafts, the unaddressed."""

    def wanted(member: str | None, label: str | None) -> bool:
        if team_member is not None and not same_person(member, team_member):
            return False
        return project is None or (label or "").strip().casefold() == project.strip().casefold()

    by_item: dict[str, dict[str, Mapping[str, Any]]] = {}
    new_items: list[tuple[str, Mapping[str, object]]] = []
    for signal in signals:
        kind = signal["signal_kind"]
        if kind == SignalKind.NEW_ITEM.value:
            row = signal["draft_row"] or {}
            if wanted(row.get("team_member"), row.get("project")):
                new_items.append(
                    (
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
    ordered = sorted(by_item, key=lambda key: (items[key].row_no if key in items else 10**9, key))
    entries: list[tuple[str, Mapping[str, object]]] = []
    unaddressed: list[tuple[str, Mapping[str, object]]] = []
    for key in ordered:
        kinds = by_item[key]
        item = items.get(key)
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
            entries.append(("items", entry))
        left = kinds.get(SignalKind.UNADDRESSED.value)
        if left is not None:
            unaddressed.append(
                (
                    "unaddressed",
                    {
                        "item_key": key,
                        "team_member": member,
                        "signal_id": left["signal_id"],
                        "version": left["version"],
                    },
                )
            )
    return [*entries, *new_items, *unaddressed]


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
