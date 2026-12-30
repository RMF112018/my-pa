"""Write back into reMarkable notebooks: the transcription append and the Plaud summary insert.

WP-RMNT-2 (design T3 and "Plaud summary as page 1"). Two `cycles`-plane steps,
each off unless its own switch is on (`MY_PA_NOTEBOOK_APPEND_ENABLED`,
`MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED`), both under the notebook lock (one
rmapi process at a time on the shared credential, never overlapping a
delivery or a pull), each inside its own run budget. Neither ever runs
`put --force`, the one rmapi verb that deletes handwriting.

**The append** (`NotebookWriter.append_due`) takes each `transcribed` read:

1. Downloads the notebook and recomputes its ink set (with my-pa's own summary
   pages unnumbered). Different from the read's: the read goes `stale`
   (`ink_changed`) and the next pull makes a new `pending` version; nothing is
   written over ink nobody has read (AC-T5).
2. Takes the base page count from that fresh download (never the read's stored
   count) and finds the typed transcription pages an earlier append left at
   the end (their `NOT HANDWRITING` footer). Ink on any of those pages refuses
   the append (`ink_on_transcription_pages`): dropping them would orphan it.
3. Draws the read's newest transcription as typed pages (header, page and
   person, section labels, DONE/BLOCKED/CANCEL marks, `[?]` kept, footer
   `TRANSCRIPTION / {client} / v{version}`), and builds the document's own PDF
   without the earlier typed pages plus the new ones: a re-transcription
   replaces, never stacks. Identical pages already there: `already_appended`,
   nothing uploaded.
4. `stat`s again (the document must not have moved since the download), then
   `put --content-only`: only the PDF changes; page ids, `.content` and every
   `.rm` stay, so the ink digest does not move and the read stays `appended`.
5. Downloads again and verifies: the same ink digest, and the PDF page count =
   base + appended. Then `appended` with the page range recorded.

**The summary insert** (`NotebookWriter.summary_due`) takes each delivered
notebook whose Meeting ended inside the window and has a Plaud summary of its
OWN -- the Meeting's newest note version that is one, else `summary.md` beside
the Meeting's own current transcript. Never another Meeting's (no
substitution). An unchanged summary digest is `unchanged` with no rmapi call.
Otherwise:

1. Downloads; a page 1 that already carries `PLAUD SUMMARY` that my-pa did not
   put there (the 2026-12-05 manual pilot) is recorded as `external` and never
   rewritten.
2. Rebuilds the `.rmdoc` (`domain.meeting.notebook_writes.rebuild_front`): a
   new document id, the summary pages in front with new page ids, every
   `redir` shifted, every `.rm` copied; a revised summary replaces the pages
   recorded for the previous one. The rebuild's ink digest (summary pages
   unnumbered) must equal the download's before anything is uploaded.
   Nothing is attempted while the notebook was modified on the tablet within
   the quiet period (`notebook_active`, default 60 minutes): the user may still
   be writing.
3. Records the new page ids as pending, makes the archive folder, re-downloads
   and compares the ink and the cloud identity (race guard), requires enough
   run budget left for the upload (`budget_exhausted`, nothing moved), `mv`s
   the original into `{archive}/{original document id}` and `put`s the rebuilt
   document (no `--force`). From the `mv` on, every rmapi call runs without
   the run-budget cap (each still has its own per-call timeout): the restore
   and the checks must never be skipped for lack of budget. A failed `put`
   first `stat`s the notebook's path: the rebuilt document there means the
   upload landed after all (verified as below); anything else there blocks
   `put_uncertain`; nothing there moves the original back and blocks
   `put_failed` (a refusal is never retried hourly with the notebook moved
   out and back each time).
4. Checks the archived original: the same document and the same ink as the
   race guard saw. Otherwise strokes synced between the guard and the `mv`
   are only in the archive: blocked `original_changed_after_guard`, with a
   notice naming the archive folder.
5. Downloads again: the ink digest must be equal and the PDF = summary pages +
   the rest. Then the page ids are recorded as the notebook's summary pages,
   which the pull leaves out of its numbering: identical ink stays the same
   read (no new pending version).

A refusal of the rebuild itself that the next run would only repeat (ink on a
summary page, a `.content` or member the rebuild does not understand) blocks
the summary insert of that notebook (`summary_blocked_reason`) instead of
being retried every hour; the append is never stopped by it. Only a write
whose effect on the notebook is uncertain blocks both steps. An `mv` that
reports failure is checked like a failed `put`: both places are `stat`ed and
the original moved back when it is in the archive (`move_failed`,
`move_uncertain`).

**Waiting, not blocking (WP-RMNT-2b).** A notebook never opened on the tablet
(`notebook_unopened`) gets no summary and nothing recorded; it is not
downloaded again until its cloud identity moves. A `.content` that names every
PDF page except a trailing typed transcription block (an append the tablet has
not synced yet) is `awaiting_tablet_sync`, retried next run (a `stat` only
while the notebook is unchanged), for up to 7 days after the last append;
after that it is the `content_incomplete` summary block. `rate_limited` (the cloud throttling
rmapi) stops the run like `timeout`. A per-notebook failure line carries
rmapi's redacted excerpt as `detail`.

**Failing safe.** A verify that fails after an upload blocks the notebook
(`meeting_notebook_writes.blocked_reason`): no further append or insert until
the operator clears it. `page_ids_changed` is the case where the cloud
renamed the pages but kept every stroke (the ink sequence is equal): the
pages are there, so the read is still `appended`, but the next pull will see a
new ink set once, and the block keeps that from becoming an append loop. After
an append, any other difference in which every earlier stroke is still there
is new ink (the read goes `stale`); a stroke that is gone blocks the notebook
`ink_missing_after_append`, fails the read and logs a notice. No path deletes
or overwrites a `.rm`.
"""

from __future__ import annotations

import io
import re
import time
import uuid
import zipfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from my_pa.contracts.ports import (
    FileWorkspaceStore,
    NotebookDeliveryError,
    NotebookWritePort,
    RemoteDocument,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.meeting.notebook_reads import (
    DueNotebook,
    EditionAtPath,
    InkSet,
    NotebookFormatError,
    NotebookReadPage,
    NotebookReadRecord,
    NotebookReadStatus,
    NotebookTranscriptionRecord,
    ink_set,
)
from my_pa.domain.meeting.notebook_writes import (
    MAX_SUMMARY_CHARACTERS,
    MAX_SUMMARY_PAGES,
    MAX_TRANSCRIPTION_PAGES,
    SUMMARY_MARKER,
    TRANSCRIPTION_MARKER,
    LayoutItem,
    NotebookWriteError,
    NotebookWriteState,
    clean_summary,
    ink_sequence,
    is_plaud_summary,
    is_transcription_page,
    rebuild_front,
    summary_digest,
    summary_items,
    trailing_marked,
    transcription_footer,
    transcription_items,
)

__all__ = [
    "DEFAULT_ARCHIVE_FOLDER",
    "MAX_WRITES_PER_RUN",
    "TABLET_SYNC_WAIT",
    "NotebookWriteSettings",
    "NotebookWriteStore",
    "NotebookWriter",
    "TypedPageRenderer",
    "WriteOutcome",
    "WriteReport",
]

#: Where the original of a notebook goes before its rebuilt copy is uploaded
#: (one sub-folder per original document id, so two inserts never collide).
DEFAULT_ARCHIVE_FOLDER: Final = "/TBR/Archive/_pre-summary originals"
MAX_WRITES_PER_RUN: Final = 50
#: Only the Meeting's newest note version is looked at for a Plaud summary.
_NOTE_VERSIONS: Final = 1
_MAX_MEMBER_BYTES: Final = 100_000_000
_MAX_MEMBERS: Final = 5_000
_MAX_ARCHIVE_BYTES: Final = 300_000_000
_SUMMARY_FILE: Final = "summary.md"
_MEETINGS_PREFIX: Final = "My PA/Meetings/"
#: rmapi outcomes after which the step stops for this run (as the pull does).
_CIRCUIT: Final = frozenset(
    {"timeout", "unreachable", "budget_exhausted", "auth_refused", "rate_limited"}
)
#: Outcomes that leave nothing changed and need no log line.
_QUIET: Final = frozenset(
    {
        "unchanged",
        "no_summary",
        "append_blocked",
        "summary_blocked",
        "notebook_active",
        "notebook_unopened",
    }
)
#: Rebuild refusals the next run would only repeat: the notebook is blocked.
_PERMANENT_REBUILD: Final = frozenset(
    {
        "summary_pages_inked",
        "summary_pages_missing",
        "front_order_unknown",
        "front_redir_conflict",
        "content_incomplete",
        "content_unreadable",
        "content_format_unknown",
        "member_unknown",
        "metadata_unreadable",
        "pagedata_unreadable",
    }
)
#: How long after the last append an unsynced `.content` is waited for
#: (`awaiting_tablet_sync`); after that it is the `content_incomplete` block.
TABLET_SYNC_WAIT: Final = timedelta(days=7)
#: Characters rmapi's `mv` would glob: such a notebook is never moved.
_GLOB: Final = frozenset("*?\\")

type Log = Callable[[Mapping[str, object]], None]


class NotebookWriteStore(Protocol):
    """The slice of `persistence.meeting_notebook_reads.SqlNotebookReadStore` used here."""

    def due_notebooks(
        self, principal_id: str, *, ended_after: datetime, ended_before: datetime, limit: int
    ) -> tuple[DueNotebook, ...]: ...
    def edition_at(self, principal_id: str, remote_path: str) -> EditionAtPath | None: ...
    def meeting(self, principal_id: str, meeting_id: str) -> DueNotebook | None: ...
    def read(self, principal_id: str, read_id: str) -> NotebookReadRecord | None: ...
    def own_page_ids(self, principal_id: str, remote_path: str) -> frozenset[str]: ...
    def last_appended_at(self, principal_id: str, remote_path: str) -> datetime | None: ...
    def write_state(self, principal_id: str, remote_path: str) -> NotebookWriteState | None: ...
    def save_write_state(
        self, principal_id: str, state: NotebookWriteState, at: datetime
    ) -> None: ...
    def transcribed_reads(
        self, principal_id: str, *, limit: int
    ) -> tuple[NotebookReadRecord, ...]: ...
    def latest_transcription(
        self, principal_id: str, read_id: str
    ) -> NotebookTranscriptionRecord | None: ...
    def pages(
        self, principal_id: str, read_id: str, numbers: Sequence[int]
    ) -> tuple[NotebookReadPage, ...]: ...
    def mark_appended(
        self,
        principal_id: str,
        read_id: str,
        transcription_id: str,
        first_page: int,
        page_count: int,
        at: datetime,
    ) -> bool: ...
    def mark_read(
        self,
        principal_id: str,
        read_id: str,
        status: NotebookReadStatus,
        reason_code: str | None,
        at: datetime,
        *,
        expected: Sequence[NotebookReadStatus],
    ) -> bool: ...
    def note_versions(
        self, principal_id: str, meeting_id: str, *, limit: int
    ) -> tuple[tuple[str, str], ...]: ...
    def transcript_location(
        self, principal_id: str, meeting_id: str
    ) -> tuple[str, str, bool] | None: ...


type Sessions = Callable[[], AbstractContextManager[NotebookWriteStore]]


class TypedPageRenderer(Protocol):
    """`infrastructure.meeting_notebooks.typed_pages.TypedPages`."""

    def page_count(self, pdf: bytes) -> int: ...
    def page_size(self, pdf: bytes, index: int) -> tuple[float, float]: ...
    def page_texts(self, pdf: bytes) -> tuple[str, ...]: ...
    def compose(self, parts: Sequence[tuple[bytes, int, int]]) -> bytes: ...
    def summary_pdf(
        self,
        items: Sequence[LayoutItem],
        *,
        size: tuple[float, float],
        topic: str,
        date_label: str,
        time_label: str,
    ) -> bytes: ...
    def transcription_pdf(
        self,
        items: Sequence[LayoutItem],
        *,
        size: tuple[float, float],
        topic: str,
        date_label: str,
        time_label: str,
        footer: str,
        first_page: int,
        total_pages: int | None = None,
    ) -> bytes: ...


@dataclass(frozen=True, slots=True)
class NotebookWriteSettings:
    """`MY_PA_NOTEBOOK_WRITES_*` and the archive folder, validated by `bootstrap.settings`."""

    timezone: str
    archive_folder: str = DEFAULT_ARCHIVE_FOLDER
    #: The summary insert's window, as the pull's: from the Meeting's end ...
    after_end: timedelta = timedelta(minutes=15)
    #: ... until this long after it.
    window: timedelta = timedelta(days=7)
    #: One run's wall-clock budget.
    run_budget: timedelta = timedelta(seconds=120)
    #: Budget that must be left before an insert moves the original (the
    #: upload's own per-call timeout); less, and nothing is moved this run.
    insert_reserve: timedelta = timedelta(seconds=45)
    #: No insert while the notebook was modified on the tablet this recently.
    quiet_period: timedelta = timedelta(minutes=60)


@dataclass(frozen=True, slots=True)
class WriteOutcome:
    """One notebook: a closed code, and the read it concerned when there was one."""

    remote_path: str
    code: str
    read_id: str | None = None
    detail: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class WriteReport:
    due: int
    counts: Mapping[str, int]


class _Stop(Exception):  # noqa: N818 - an internal early return with its outcome code
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _all_members(archive: bytes) -> dict[str, bytes]:
    """Every file member of one `.rmdoc`, bounded (the rebuild copies them)."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as opened:
            infos = [info for info in opened.infolist() if not info.is_dir()]
            if len(infos) > _MAX_MEMBERS:
                raise NotebookFormatError("archive_too_large")
            total = 0
            members: dict[str, bytes] = {}
            for info in infos:
                total += info.file_size
                if info.file_size > _MAX_MEMBER_BYTES or total > _MAX_ARCHIVE_BYTES:
                    raise NotebookFormatError("archive_too_large")
                if info.filename.startswith("/") or ".." in info.filename.split("/"):
                    raise NotebookFormatError("archive_unreadable")
                members[info.filename] = opened.read(info)
            return members
    except (zipfile.BadZipFile, OSError, RuntimeError):
        raise NotebookFormatError("archive_unreadable") from None


def _zipped(members: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(members):
            archive.writestr(name, members[name])
    return buffer.getvalue()


def _same(first: RemoteDocument, second: RemoteDocument | None) -> bool:
    return (
        second is not None
        and second.document_id == first.document_id
        and second.modified_client == first.modified_client
        and second.version == first.version
    )


def _modified_at(document: RemoteDocument) -> datetime | None:
    """`ModifiedClient` as a time (fractions past microseconds dropped), or None."""
    text = document.modified_client
    if not text:
        return None
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.strip()).replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _strokes_kept(before: InkSet, after: InkSet) -> bool:
    """Every `.rm` of `before` is still in `after`, byte for byte (more is fine)."""
    left = Counter(digest for _page_id, digest in after.ink)
    left.subtract(digest for _page_id, digest in before.ink)
    return all(count >= 0 for count in left.values())


def _awaiting_tablet_sync(ink: InkSet, texts: Sequence[str]) -> bool:
    """The `.content` names every PDF page but the trailing typed transcription block.

    That is the notebook right after an append, before the tablet has synced
    the pages `put --content-only` added (WP-RMNT-2b). Anything else a
    `.content` leaves out stays `content_incomplete`, a summary block.
    """
    typed = trailing_marked(texts, TRANSCRIPTION_MARKER)
    named = sorted(page.pdf_index for page in ink.pages if page.pdf_index is not None)
    return typed > 0 and named == list(range(len(texts) - typed))


def _split(path: str) -> tuple[str, str]:
    folder, _, name = path.rpartition("/")
    return folder, name


class NotebookWriter:
    """The append and summary insert steps and their operator CLI (module docstring)."""

    def __init__(
        self,
        *,
        sessions: Sessions,
        writer: NotebookWritePort | None,
        renderer: TypedPageRenderer,
        stores: Callable[[str], FileWorkspaceStore],
        settings: NotebookWriteSettings,
        clock: Callable[[], datetime],
        log: Log,
        monotonic: Callable[[], float] = time.monotonic,
        new_id: Callable[[], str] = lambda: str(uuid.uuid4()),
    ) -> None:
        self._sessions = sessions
        self._writer = writer
        self._renderer = renderer
        self._stores = stores
        self._settings = settings
        self._clock = clock
        self._log = log
        self._monotonic = monotonic
        self._new_id = new_id
        #: In memory (WP-RMNT-2b): the cloud identity of each notebook whose last
        #: download was never opened on the tablet, so it is not downloaded
        #: again every run until that identity moves.
        self._unopened: dict[str, RemoteDocument] = {}
        #: In memory: the cloud identity of each notebook waiting for the tablet
        #: to list an append's pages, so an unchanged one is only `stat`ed.
        self._awaiting: dict[str, RemoteDocument] = {}

    # ---- the steps ------------------------------------------------------------------

    def append_due(self, principal_id: str) -> WriteReport:
        with self._sessions() as store:
            due = store.transcribed_reads(principal_id, limit=MAX_WRITES_PER_RUN)
        return self._run(
            due,
            lambda read, deadline: self._append_one(principal_id, read, deadline),
            lambda read: read.remote_path,
            "notebook_append.notebook",
        )

    def summary_due(self, principal_id: str) -> WriteReport:
        now = self._clock()
        with self._sessions() as store:
            due = store.due_notebooks(
                principal_id,
                ended_after=now - self._settings.window,
                ended_before=now - self._settings.after_end,
                limit=MAX_WRITES_PER_RUN,
            )
        return self._run(
            due,
            lambda notebook, deadline: self._summary_one(principal_id, notebook, deadline),
            lambda notebook: notebook.remote_path,
            "notebook_summary.notebook",
        )

    def append_now(self, principal_id: str, read_id: str) -> WriteOutcome:
        """`notebook-writes append`: one `transcribed` read now (operator CLI)."""
        with self._sessions() as store:
            read = store.read(principal_id, read_id)
        if read is None:
            return WriteOutcome("", "not_found")
        if read.status is not NotebookReadStatus.TRANSCRIBED:
            return WriteOutcome(read.remote_path, "not_transcribed", read.read_id)
        deadline = self._monotonic() + self._settings.run_budget.total_seconds()
        return self._guarded(
            read.remote_path,
            lambda: self._append_one(principal_id, read, deadline),
            "notebook_append.notebook",
        )

    def summary_now(self, principal_id: str, meeting_id: str, remote_path: str) -> WriteOutcome:
        """`notebook-writes summary`: one notebook now, ignoring the window (operator CLI)."""
        with self._sessions() as store:
            meeting = store.meeting(principal_id, meeting_id)
        if meeting is None:
            return WriteOutcome(remote_path, "not_found")
        notebook = replace(meeting, remote_path=remote_path)
        deadline = self._monotonic() + self._settings.run_budget.total_seconds()
        return self._guarded(
            remote_path,
            lambda: self._summary_one(principal_id, notebook, deadline),
            "notebook_summary.notebook",
        )

    # ---- the run --------------------------------------------------------------------

    def _run[T](
        self,
        due: Sequence[T],
        one: Callable[[T, float], WriteOutcome],
        path_of: Callable[[T], str],
        event: str,
    ) -> WriteReport:
        started = self._monotonic()
        deadline = started + self._settings.run_budget.total_seconds()
        counts: dict[str, int] = {}
        if due and self._writer is None:
            return WriteReport(due=len(due), counts={"writer_unconfigured": 1})
        for index, item in enumerate(due):
            if self._monotonic() >= deadline:
                counts["budget_exhausted"] = counts.get("budget_exhausted", 0) + len(due) - index
                break
            outcome = self._guarded(path_of(item), partial(one, item, deadline), event)
            counts[outcome.code] = counts.get(outcome.code, 0) + 1
            if outcome.code in _CIRCUIT:
                left = len(due) - index - 1
                if left:
                    counts["circuit_open"] = left
                break
        return WriteReport(due=len(due), counts=dict(sorted(counts.items())))

    def _guarded(self, path: str, run: Callable[[], WriteOutcome], event: str) -> WriteOutcome:
        if self._writer is None:
            return WriteOutcome(path, "writer_unconfigured")
        try:
            outcome = run()
        except _Stop as stop:
            outcome = WriteOutcome(path, stop.code)
        except NotebookDeliveryError as error:
            outcome = WriteOutcome(path, error.code, detail=error.redacted_excerpt)
        except (NotebookFormatError, NotebookWriteError) as error:
            outcome = WriteOutcome(path, error.code)
        except Exception:
            outcome = WriteOutcome(path, "internal_error")
        if outcome.code not in _QUIET:
            self._log(
                {
                    "event": event,
                    "outcome": outcome.code,
                    "read_id": outcome.read_id,
                    # rmapi's redacted excerpt (WP-RMNT-2b), only on an rmapi failure.
                    **({"detail": outcome.detail} if outcome.detail else {}),
                }
            )
        return outcome

    def _bounded(self, deadline: float) -> NotebookWritePort:
        if self._writer is None:
            raise _Stop("writer_unconfigured")
        left = deadline - self._monotonic()
        if left <= 0:
            raise _Stop("budget_exhausted")
        return self._writer.with_time_left(left)

    def _fetch(
        self, writer: NotebookWritePort, path: str, own: frozenset[str]
    ) -> tuple[dict[str, bytes], InkSet]:
        members = _all_members(writer.download(path))
        return members, ink_set(members, own_pages=own)

    def _labels(self, start: datetime | None, timezone: str | None) -> tuple[str, str]:
        if start is None:
            return "", ""
        try:
            zone = ZoneInfo(timezone or self._settings.timezone)
        except (KeyError, ValueError):
            zone = ZoneInfo(self._settings.timezone)
        local = start.astimezone(zone)
        clock = local.strftime("%I:%M %p").lstrip("0")
        return local.strftime("%m/%d/%y"), f"{clock} {local.tzname() or ''}".rstrip()

    def _block(self, principal_id: str, state: NotebookWriteState, reason: str) -> None:
        with self._sessions() as store:
            store.save_write_state(
                principal_id, replace(state, blocked_reason=reason), self._clock()
            )

    def _summary_block(self, principal_id: str, state: NotebookWriteState, reason: str) -> None:
        """Stop the summary insert only: a refusal that says nothing about the append."""
        with self._sessions() as store:
            store.save_write_state(
                principal_id, replace(state, summary_blocked_reason=reason), self._clock()
            )

    def _sync_pending(self, principal_id: str, path: str) -> bool:
        """The last append into `path` is recent enough to wait for the tablet's sync."""
        with self._sessions() as store:
            appended = store.last_appended_at(principal_id, path)
        return appended is not None and self._clock() - appended < TABLET_SYNC_WAIT

    def _notice(self, event: str, code: str, **fields: object) -> None:
        """The one-line failure notice (design T3 step 4): a closed code, no content."""
        self._log({"event": event, "notice": code, **fields})

    def _unbounded(self) -> NotebookWritePort:
        if self._writer is None:
            raise _Stop("writer_unconfigured")
        return self._writer

    # ---- the append -----------------------------------------------------------------

    def _append_one(
        self, principal_id: str, read: NotebookReadRecord, deadline: float
    ) -> WriteOutcome:
        path, meeting_id = read.remote_path, read.meeting_id
        if meeting_id is None:
            return WriteOutcome(path, "not_a_meeting")  # a daily report's: only ever read
        folder, name = _split(path)
        with self._sessions() as store:
            state = store.write_state(principal_id, path) or NotebookWriteState(
                remote_path=path, meeting_id=meeting_id
            )
            own = store.own_page_ids(principal_id, path)
            latest = store.latest_transcription(principal_id, read.read_id)
            stored = store.pages(principal_id, read.read_id, read.ink_pages)
            edition = store.edition_at(principal_id, path)
        if edition is not None:
            return WriteOutcome(path, "immutable_edition", read.read_id)
        if state.blocked_reason is not None:
            return WriteOutcome(path, "append_blocked", read.read_id)
        if latest is None:
            return WriteOutcome(path, "no_transcription", read.read_id)
        writer = self._bounded(deadline)
        first = writer.stat(path)
        if first is None:
            return self._fail(principal_id, read, "notebook_missing")
        members, ink = self._fetch(writer, path, own)
        if ink.sha256 != read.ink_set_sha256:
            # New or different handwriting: never append over unread ink. The
            # next pull makes the new version pending (design T3 step 1).
            with self._sessions() as store:
                store.mark_read(
                    principal_id,
                    read.read_id,
                    NotebookReadStatus.STALE,
                    "ink_changed",
                    self._clock(),
                    expected=(NotebookReadStatus.TRANSCRIBED,),
                )
            return WriteOutcome(path, "ink_changed", read.read_id)
        pdf = members.get(ink.pdf_member) if ink.pdf_member else None
        if pdf is None:
            return self._fail(principal_id, read, "no_document_pdf")
        texts = self._renderer.page_texts(pdf)
        old = trailing_marked(texts, TRANSCRIPTION_MARKER)
        base = len(texts) - old
        if base < 1:
            return self._fail(principal_id, read, "no_document_pdf")
        inked = {page_id for page_id, _ in ink.ink}
        if old and any(
            page.page_id in inked and page.pdf_index is not None and page.pdf_index >= base
            for page in ink.pages
        ):
            return self._fail(principal_id, read, "ink_on_transcription_pages")
        tablet = {}
        for number in read.ink_pages:
            try:
                tablet[number] = ink.tablet_position(number)
            except KeyError:
                return self._fail(principal_id, read, "ink_pages_unknown")
        items = transcription_items(
            latest.document,
            tablet_pages=tablet,
            typed_texts={page.number: page.typed_text for page in stored},
        )
        date_label, time_label = self._labels(read.meeting_start_at, read.meeting_timezone)
        typed = self._renderer.transcription_pdf(
            items,
            size=self._renderer.page_size(pdf, base - 1),
            topic=read.meeting_title or read.notebook_name,
            date_label=date_label,
            time_label=time_label,
            footer=transcription_footer(latest.client_id, read.version),
            first_page=base + 1,
        )
        added = self._renderer.page_count(typed)
        if added > MAX_TRANSCRIPTION_PAGES:
            return self._fail(principal_id, read, "transcription_too_long")
        typed_texts = self._renderer.page_texts(typed)
        if not all(is_transcription_page(text) for text in typed_texts):
            # A page a later run could not recognise as typed would be kept as
            # the user's and the next transcription stacked after it.
            return self._fail(principal_id, read, "typed_marker_missing")
        if old == added and texts[base:] == typed_texts:
            return self._appended(principal_id, read, latest, base, added, "already_appended")
        combined = self._renderer.compose([(pdf, 0, base), (typed, 0, added)])
        if not _same(first, writer.stat(path)):
            raise _Stop("changed_during_append")
        writer.put_content_only(folder, name, combined)
        # The check after an upload is never skipped for lack of run budget.
        after_members, after = self._fetch(self._unbounded(), path, own)
        if after.sha256 != ink.sha256:
            if ink_sequence(after) == ink_sequence(ink):
                # The cloud renamed the pages and kept every stroke: the typed
                # pages are in, but the next pull will see a new ink set once.
                # Block the notebook so that cannot become an append loop.
                self._block(principal_id, state, "page_ids_changed")
                outcome = self._appended(principal_id, read, latest, base, added, "appended")
                return replace(outcome, code="page_ids_changed")
            if not _strokes_kept(ink, after):
                # A stroke that was there before the upload is not there now:
                # never mistaken for "the user wrote more". Blocked, failed,
                # and a notice for the operator (the tablet may still have it).
                self._block(principal_id, state, "ink_missing_after_append")
                self._notice(
                    "notebook_append.notice", "ink_missing_after_append", read_id=read.read_id
                )
                return self._fail(principal_id, read, "ink_missing_after_append")
            moved = Counter(digest for _p, digest in after.ink) == Counter(
                digest for _p, digest in ink.ink
            )
            if moved:
                # The very same strokes, on other pages or in another order,
                # and not a plain rename: the upload moved them, not the user.
                # The read goes stale (the next pull versions the new places
                # once), and the block stops a re-transcription loop.
                self._block(principal_id, state, "ink_moved_after_append")
                self._notice(
                    "notebook_append.notice", "ink_moved_after_append", read_id=read.read_id
                )
            with self._sessions() as store:
                store.mark_read(
                    principal_id,
                    read.read_id,
                    NotebookReadStatus.STALE,
                    "ink_moved_after_append" if moved else "ink_changed_after_append",
                    self._clock(),
                    expected=(NotebookReadStatus.TRANSCRIBED,),
                )
            code = "ink_moved_after_append" if moved else "ink_changed_after_append"
            return WriteOutcome(path, code, read.read_id)
        after_pdf = after_members.get(after.pdf_member) if after.pdf_member else None
        if after_pdf is None or self._renderer.page_count(after_pdf) != base + added:
            self._block(principal_id, state, "append_unverified")
            return self._fail(principal_id, read, "append_unverified")
        return self._appended(principal_id, read, latest, base, added, "appended")

    def _appended(
        self,
        principal_id: str,
        read: NotebookReadRecord,
        latest: NotebookTranscriptionRecord,
        base: int,
        added: int,
        code: str,
    ) -> WriteOutcome:
        with self._sessions() as store:
            done = store.mark_appended(
                principal_id,
                read.read_id,
                latest.transcription_id,
                base + 1,
                added,
                self._clock(),
            )
        # A newer submit landed meanwhile: the read stays `transcribed` and the
        # next run appends that one in place of these pages.
        return WriteOutcome(read.remote_path, code if done else "superseded", read.read_id)

    def _fail(self, principal_id: str, read: NotebookReadRecord, reason: str) -> WriteOutcome:
        with self._sessions() as store:
            store.mark_read(
                principal_id,
                read.read_id,
                NotebookReadStatus.FAILED,
                reason,
                self._clock(),
                expected=(NotebookReadStatus.TRANSCRIBED,),
            )
        return WriteOutcome(read.remote_path, reason, read.read_id)

    # ---- the summary insert ---------------------------------------------------------

    def _summary(self, principal_id: str, meeting_id: str) -> tuple[str, str] | None:
        """The Meeting's OWN Plaud summary: (source, markdown), or None. Never another's."""
        with self._sessions() as store:
            notes = store.note_versions(principal_id, meeting_id, limit=_NOTE_VERSIONS)
            location = store.transcript_location(principal_id, meeting_id)
        for _note_version_id, markdown in notes:
            if is_plaud_summary(markdown):
                return "note_version", markdown
        if location is None:
            return None
        workspace_id, transcript, shared = location
        if shared:
            # The same transcript folder (or file) is attached to another
            # Meeting too: its `summary.md` cannot be told apart as this one's.
            raise _Stop("summary_ambiguous")
        folder = transcript.rpartition("/")[0]
        if not folder.startswith(_MEETINGS_PREFIX):
            return None
        text = self._read_file(workspace_id, f"{folder}/{_SUMMARY_FILE}")
        return None if text is None else ("transcript_folder", text)

    def _read_file(self, workspace_id: str, path: str) -> str | None:
        try:
            store = self._stores(workspace_id)
            entry = store.stat(path)
            if entry.size is None or entry.size > MAX_SUMMARY_CHARACTERS * 4:
                return None
            reader = store.open_download(path, expected_version=entry.version)
            try:
                data = b"".join(reader.read_range(0, entry.size))
            finally:
                reader.close()
        except FilesRefusal:
            return None
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return text if len(text) <= MAX_SUMMARY_CHARACTERS else None

    def _summary_one(
        self, principal_id: str, notebook: DueNotebook, deadline: float
    ) -> WriteOutcome:
        path, meeting_id = notebook.remote_path, notebook.meeting_id
        if meeting_id is None:
            return WriteOutcome(path, "not_a_meeting")
        folder, name = _split(path)
        with self._sessions() as store:
            state = store.write_state(principal_id, path) or NotebookWriteState(
                remote_path=path, meeting_id=meeting_id
            )
            own = store.own_page_ids(principal_id, path)
            edition = store.edition_at(principal_id, path)
        if edition is not None:
            # Whether a recording's summary may ever go into one is not decided. Until then: no.
            return WriteOutcome(path, "immutable_edition")
        if state.blocked_reason is not None or state.summary_blocked_reason is not None:
            return WriteOutcome(path, "summary_blocked")
        if _GLOB.intersection(path):
            # rmapi's `mv` globs its source: such a name is never moved.
            self._summary_block(principal_id, state, "name_unsupported")
            return WriteOutcome(path, "name_unsupported")
        found = self._summary(principal_id, meeting_id)
        if found is None:
            return WriteOutcome(path, "no_summary")
        source, markdown = found
        items = summary_items(clean_summary(markdown))
        if not items:
            return WriteOutcome(path, "summary_empty")
        digest = summary_digest(items)
        if state.summary_sha256 == digest:
            return WriteOutcome(path, "unchanged")
        writer = self._bounded(deadline)
        first = writer.stat(path)
        if first is None:
            return WriteOutcome(path, "missing")
        modified = _modified_at(first)
        if modified is None or self._clock() - modified < self._settings.quiet_period:
            # The user may still be writing (or the time is unreadable): the
            # next run looks again. Nothing downloaded, nothing moved.
            return WriteOutcome(path, "notebook_active")
        if _same(first, self._unopened.get(path)):
            return WriteOutcome(path, "notebook_unopened")
        if path in self._awaiting:
            if _same(first, self._awaiting[path]) and self._sync_pending(principal_id, path):
                return WriteOutcome(path, "awaiting_tablet_sync")
            del self._awaiting[path]
        try:
            members, ink = self._fetch(writer, path, own)
        except NotebookFormatError as error:
            if error.code == "notebook_unopened":
                # Never opened on the tablet: nothing recorded, the next run
                # whose `stat` shows a change looks again (WP-RMNT-2b).
                self._unopened[path] = first
            raise
        self._unopened.pop(path, None)
        pdf = members.get(ink.pdf_member) if ink.pdf_member else None
        if pdf is None:
            return WriteOutcome(path, "no_document_pdf")
        texts = self._renderer.page_texts(pdf)
        old_front = state.summary_page_ids
        if not old_front and state.pending_page_ids:
            # An earlier insert's upload landed but its outcome was never
            # recorded (a crash, or a block since cleared): those pages are
            # ours if they are the notebook's first pages and carry the footer.
            earlier = state.pending_page_ids
            front = {page.page_id: page.pdf_index for page in ink.pages}
            if [front.get(page_id) for page_id in earlier] == list(range(len(earlier))) and all(
                SUMMARY_MARKER in text for text in texts[: len(earlier)]
            ):
                old_front = earlier
        if not old_front:
            if texts and SUMMARY_MARKER in texts[0]:
                # Inserted by hand (the 2026-12-05 pilot): its pages are not
                # ours to number or replace. Remember the summary so later runs
                # are a database read only.
                with self._sessions() as store:
                    store.save_write_state(
                        principal_id,
                        replace(state, summary_sha256=digest, summary_source="external"),
                        self._clock(),
                    )
                return WriteOutcome(path, "summary_external")
        else:
            present = {page.page_id for page in ink.pages}
            if not set(old_front) <= present or any(
                SUMMARY_MARKER not in text for text in texts[: len(old_front)]
            ):
                self._summary_block(principal_id, state, "summary_pages_missing")
                return WriteOutcome(path, "summary_pages_missing")
        kept = len(texts) - len(old_front)
        if kept < 1:
            return WriteOutcome(path, "no_document_pdf")
        date_label, time_label = self._labels(notebook.start_at, notebook.timezone_name)
        summary = self._renderer.summary_pdf(
            items,
            size=self._renderer.page_size(pdf, len(old_front)),
            topic=notebook.title,
            date_label=date_label,
            time_label=time_label,
        )
        count = self._renderer.page_count(summary)
        if count > MAX_SUMMARY_PAGES:
            return WriteOutcome(path, "summary_too_long")
        if not all(SUMMARY_MARKER in text for text in self._renderer.page_texts(summary)):
            return WriteOutcome(path, "summary_marker_missing")
        combined = self._renderer.compose([(summary, 0, count), (pdf, len(old_front), len(texts))])
        document_id = self._new_id()
        page_ids = tuple(self._new_id() for _ in range(count))
        try:
            rebuilt = rebuild_front(
                members,
                pdf=combined,
                pdf_pages=count + kept,
                old_front=old_front,
                old_pdf_front=len(old_front),
                document_id=document_id,
                page_ids=page_ids,
            )
        except NotebookWriteError as error:
            if (
                error.code == "content_incomplete"
                and _awaiting_tablet_sync(ink, texts)
                and self._sync_pending(principal_id, path)
            ):
                # Typed transcription pages an append added are in the PDF but
                # not yet in the cloud's `.content` (the tablet lists them when
                # it next syncs): a deferral for up to TABLET_SYNC_WAIT after
                # the append, then the block below (WP-RMNT-2b).
                self._awaiting[path] = first
                return WriteOutcome(path, "awaiting_tablet_sync")
            if error.code in _PERMANENT_REBUILD:
                self._summary_block(principal_id, state, error.code)
            raise
        if ink_set(rebuilt, own_pages=frozenset(page_ids)).sha256 != ink.sha256:
            # The rebuild would move or orphan a stroke: never uploaded, and
            # never retried hourly either.
            self._summary_block(principal_id, state, "rebuild_mismatch")
            return WriteOutcome(path, "rebuild_mismatch")
        archive = _zipped(rebuilt)
        # The new ids are recorded before anything is uploaded: whatever
        # happens next, a pull never numbers them as the user's pages.
        pending = replace(state, pending_page_ids=page_ids)
        with self._sessions() as store:
            store.save_write_state(principal_id, pending, self._clock())
        holding = f"{self._settings.archive_folder}/{first.document_id}"
        # Made before the race guard, so nothing but the guard itself sits
        # between the last look at the ink and the `mv`.
        writer.ensure_folder(holding)
        # Race guard: the ink and the cloud identity must still be what we read.
        _again_members, again = self._fetch(writer, path, own)
        if again.sha256 != ink.sha256 or not _same(first, writer.stat(path)):
            return WriteOutcome(path, "changed_during_insert")
        if deadline - self._monotonic() < self._settings.insert_reserve.total_seconds():
            # Not enough budget left for the upload: nothing is moved this run.
            return WriteOutcome(path, "budget_exhausted")
        archived = f"{holding}/{name}"
        try:
            writer.move(path, holding)
        except NotebookDeliveryError as error:
            return WriteOutcome(
                path,
                self._after_failed_move(principal_id, pending, path, folder, archived, first),
                detail=error.redacted_excerpt,
            )
        # From here on nothing is cut short by the run budget (module docstring).
        unbounded = self._unbounded()
        try:
            unbounded.put_document(folder, name, archive)
        except NotebookDeliveryError as error:
            landed = self._after_failed_put(
                principal_id, pending, path, folder, archived, document_id
            )
            if landed is not None:
                return WriteOutcome(path, landed, detail=error.redacted_excerpt)
        held = unbounded.stat(archived)
        if held is None or held.document_id != first.document_id:
            self._block(principal_id, pending, "original_changed_after_guard")
            self._notice("notebook_summary.notice", "original_changed_after_guard", archive=holding)
            return WriteOutcome(path, "original_changed_after_guard")
        _held_members, held_ink = self._fetch(unbounded, archived, own)
        if held_ink.sha256 != ink.sha256:
            # Strokes synced between the guard and the `mv` are only in the
            # archived original: the operator copies them back.
            self._block(principal_id, pending, "original_changed_after_guard")
            self._notice("notebook_summary.notice", "original_changed_after_guard", archive=holding)
            return WriteOutcome(path, "original_changed_after_guard")
        after_members, after = self._fetch(unbounded, path, own | frozenset(page_ids))
        after_pdf = after_members.get(after.pdf_member) if after.pdf_member else None
        if after.sha256 != ink.sha256:
            reason = (
                "page_ids_changed"
                if ink_sequence(after) == ink_sequence(ink)
                else "insert_unverified"
            )
            self._block(principal_id, pending, reason)
            return WriteOutcome(path, reason)
        if after_pdf is None or self._renderer.page_count(after_pdf) != count + kept:
            self._block(principal_id, pending, "insert_unverified")
            return WriteOutcome(path, "insert_unverified")
        with self._sessions() as store:
            store.save_write_state(
                principal_id,
                replace(
                    state,
                    summary_page_ids=page_ids,
                    pending_page_ids=(),
                    summary_sha256=digest,
                    summary_source=source,
                    summary_document_id=document_id,
                ),
                self._clock(),
            )
        return WriteOutcome(path, "inserted" if not old_front else "replaced")

    def _after_failed_put(
        self,
        principal_id: str,
        pending: NotebookWriteState,
        path: str,
        folder: str,
        archived: str,
        document_id: str,
    ) -> str | None:
        """After a `put` error: None when the rebuilt document landed anyway, else the outcome.

        The path is looked at before anything moves back: a document there
        that is not the rebuild (an upload that landed under another id, or
        anything else) is never moved over -- `put_uncertain`, blocked.
        Nothing there: the original goes back and the notebook is blocked
        `put_failed`; if the move back fails too, `restore_failed`.
        """
        unbounded = self._unbounded()
        holding = archived.rpartition("/")[0]
        try:
            there = unbounded.stat(path)
        except NotebookDeliveryError:
            there = None
            uncertain = True
        else:
            uncertain = there is not None
        if there is not None and there.document_id == document_id:
            return None
        if uncertain:
            self._block(principal_id, pending, "put_uncertain")
            self._notice("notebook_summary.notice", "put_uncertain", archive=holding)
            return "put_uncertain"
        try:
            unbounded.move(archived, folder)
        except NotebookDeliveryError:
            self._block(principal_id, pending, "restore_failed")
            self._notice("notebook_summary.notice", "restore_failed", archive=holding)
            return "restore_failed"
        # The original is back where it was: only the summary insert stops.
        self._summary_block(principal_id, pending, "put_failed")
        self._notice("notebook_summary.notice", "put_failed", archive=holding)
        return "put_failed"

    def _after_failed_move(
        self,
        principal_id: str,
        pending: NotebookWriteState,
        path: str,
        folder: str,
        archived: str,
        first: RemoteDocument,
    ) -> str:
        """After an `mv` error: where is the original? Blocked with a notice unless unmoved.

        rmapi may report a failure (a timeout) after the move landed. Both
        places are looked at without the budget cap. The original at its path
        and nothing in the archive: nothing moved (`move_failed`, not blocked:
        the next run retries). The original in the archive and nothing at its path: it is moved
        back (`move_uncertain`, summary only); if that fails, or the two places
        cannot both be read, the notebook is blocked `move_uncertain` for both
        steps and the notice names the archive folder.
        """
        unbounded = self._unbounded()
        holding = archived.rpartition("/")[0]
        try:
            there = unbounded.stat(path)
            held = unbounded.stat(archived)
        except NotebookDeliveryError:
            there = held = None
            readable = False
        else:
            readable = True
        original_home = readable and there is not None and there.document_id == first.document_id
        if original_home and held is None:
            # Nothing moved: the notebook is untouched, the next run retries.
            return "move_failed"
        archived_only = (
            readable
            and there is None
            and held is not None
            and held.document_id == first.document_id
        )
        if archived_only:
            try:
                unbounded.move(archived, folder)
            except NotebookDeliveryError:
                pass
            else:
                # Back where it was: only the summary insert stops.
                self._summary_block(principal_id, pending, "move_uncertain")
                self._notice("notebook_summary.notice", "move_uncertain", archive=holding)
                return "move_uncertain"
        self._block(principal_id, pending, "move_uncertain")
        self._notice("notebook_summary.notice", "move_uncertain", archive=holding)
        return "move_uncertain"
