"""Deliver immutable notebook editions: one primary per Meeting, then separate updates.

MPI-DDEP D3 R02B. `bootstrap.prep_notebooks` composes it behind
`MY_PA_NOTEBOOK_EDITIONS_ENABLED`, which is off by default, with `EditionRmapi` as provider. The
older `meeting_notebook_delivery` is unchanged.

**Nothing is ever replaced.** `CreateOnlyProvider` can create a document under a free name
and look; it has no call that overwrites, deletes, moves or changes one. A provider that was
not admitted under the upload rule (`admitted`) is never called to create.

**The upload rule** (owner, 2026-12-30): never replace a notebook, and find and report a
duplicate. A cloud can let another writer take the same name in the same moment, so a second
document of the name is not ruled out. Ours is known by its own id and is confirmed beside the
other one. The other one is counted at every look (`Edition.remote_twins`), told as
`duplicate_notebook`, and left alone: only a person knows which of the two was written in.

**Immutable from the first possible effect.** The edition is stored as `sending` in the
transaction that reads the Meeting, its status and its prep again and finds them as built.
Only then is the provider called, once. After that the edition is never built, renamed or
sent again, whatever the answer: an answer that is lost, or an acknowledged document that
cannot be read back, leaves it `uncertain`. Only reading the document back and finding
exactly our content settles it. Its absence settles nothing, because a provider can show
a document late. While one edition of a Meeting is uncertain, no other is sent.

`NotCreatedError` is the one exception: the provider's own statement that nothing was
created. The edition is then planned again, later.

**The NAS copy** is written after that one call, so it holds what the tablet may have and
never a plan that was dropped. It is created, never replaced, and read back.

**A tick** reads every Meeting that starts within the window, to the last page, works out
what each one needs, and takes the needs by deadline until its time is spent. Meetings that
need nothing cost no place in the queue. What can still be sent goes before what is only
read back, and of those the least tried goes first, so a document that cannot be read holds
up others only by the pause. A provider that does not answer ends the tick and pauses this
process for five minutes; a restart forgets the pause.

**Reading back** goes on after the Meeting has started or was cancelled, until a week after
the sending and after the start it was sent for.

**Never two for one Meeting with the older step.** Each step looks at the other's ledger
in the transaction in which it says that it is about to send, under one lock per Meeting
(`begin_send`, `MeetingNotebookRepository.claimed_by_an_edition`). So one of them sends, and
the other then leaves the Meeting alone, for the scheduled step and the direct command alike.

**`admit`** is asked before a prep is put on a notebook, and once more just before the
sending: a prep that no finished job wrote is held back, with an alert (`prep_notebook_link`).
Without `admit` every current prep is good, as for the older step.

**Layout codes** (MPI-NCS 1.0): a prep that has them is built only from the exact version that
its job wrote (`expect`), by the pinned template and renderer (`EditionSettings.layout`), and
only when every rule of the contract holds. Anything else, and a chart that cannot be drawn,
leaves the edition `held` with reason `layout_...`: nothing is sent, and no other layout is
tried. Such a prep never becomes an update yet: two of them cannot be compared.

**A held refresh is never silent** (`domain.meeting.held_refresh`). When the current prep is
another than the notebook's and no update can tell it, that is stored with the notebook, by
one row version, and told once: when it is found, at the update's deadline and at the start of
the Meeting. A restart or a second tick tells nothing again. The notice is stored before it is
told, so a process that dies between the two leaves the alert in the status and tells the next
one. No edition is made and the provider is not asked. Only `ruling`, by somebody who may
decide it for exactly these two texts, ends it while the prep stays.

Log lines carry closed codes, counts and ids only.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final, Protocol

from my_pa.application.meeting_notebook_delivery import (
    CIRCUIT_OPEN,
    CIRCUIT_REASONS,
    NAS_MEETINGS_FOLDER,
    UPLOAD_STALE,
    NotebookPdfPort,
    backoff,
    reached_no_cloud,
)
from my_pa.contracts.ports import (
    FileWorkspaceStore,
    NotCreatedError,
    NotebookDeliveryError,
    NotebookDeliveryRecord,
    NotebookDeliveryStatus,
    RemoteDocument,
)
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.addresses import address_match_key
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.meeting.held_refresh import (
    ComparisonRuling,
    HeldOutcome,
    HeldRefresh,
    Milestone,
    notice_of,
)
from my_pa.domain.meeting.notebook import PAGE_HEIGHT, PAGE_WIDTH, NotebookLayout, is_weekend
from my_pa.domain.meeting.notebook_binding import (
    LAYOUT_PREFIX,
    NO_LAYOUT_IDENTITY,
    LayoutIdentity,
    PrepBinding,
    admitted_brief,
    layout_receipt,
)
from my_pa.domain.meeting.notebook_edition import (
    LEGACY_ID,
    RULED_NO_CHANGE,
    Changes,
    Edition,
    EditionEvent,
    EditionPhase,
    EditionPolicy,
    EditionState,
    Occurrence,
    RefreshCheck,
    RemoteState,
    build_edition,
    candidate_names,
    compare_preps,
    edition_id,
    held_refresh,
    is_cancelled,
    occurrence_status,
    schedule_digest,
    stored_answer,
)
from my_pa.domain.meeting.notebook_enriched import ContentHoldError, check_brief, has_codes
from my_pa.domain.meeting.notebook_notice import Ledger, Notice, live_notices, notice_id
from my_pa.domain.meeting.refresh_result import Delta, RefreshKind
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "UPLOAD_RULE_NOT_SET",
    "CreateOnlyProvider",
    "EditionSettings",
    "EditionStore",
    "EditionTick",
    "MeetingNotebookEditions",
    "NasCopies",
    "WorkspaceCopies",
    "editions_of",
    "read_status",
]

#: No upload rule was accepted for the provider, so nothing is sent.
UPLOAD_RULE_NOT_SET: Final = "upload_rule_not_set"
_PAGE: Final = 50
#: 2,000 Meetings within one window: more means that the read is wrong.
_MAX_PAGES: Final = 40
_NO_PROVIDER: Final = frozenset({"provider_not_configured", UPLOAD_RULE_NOT_SET})
#: The name is there, but not as our document.
_ANOTHER: Final = frozenset({"ambiguous_name", "identity_is_another"})
#: Held for the layout that is installed, not for the prep: tried again when that changes.
_OTHER_LAYOUT: Final = frozenset(
    LAYOUT_PREFIX + code
    for code in (NO_LAYOUT_IDENTITY, "another_template_sha256", "another_renderer_sha256")
)
#: A confirmed document is looked at again this often until its Meeting starts.
_RECHECK: Final = timedelta(minutes=15)
#: How long after a prep was stored its own job may still be reading it back.
_READ_BACK_WITHIN: Final = timedelta(minutes=5)
#: How long an edition that may have been sent is still read back.
_READ_BACK_FOR: Final = timedelta(days=7)
#: Meetings that started this recently are read once more, so that a miss is said.
_JUST_STARTED: Final = timedelta(minutes=15)
#: A cancelled plan goes first; then what can be sent, and only then what is only read.
_ORDER: Final = {"drop": 0, "send": 1, "settle": 2, "recheck": 3}


# ------------------------------------------------------------------------- ports


class CreateOnlyProvider(Protocol):
    """Where notebooks go. A document that exists cannot be changed through this."""

    @property
    def admitted(self) -> bool:
        """Accepted under the upload rule: it never replaces, and it finds a duplicate."""
        ...

    def create(self, folder: str, name: str, pdf: bytes, *, seconds: float) -> None:
        """Create the document under a free name, or raise.

        `NotCreatedError`: nothing was created (`name_taken`, or a refusal before anything
        was sent). Any other error: it may exist.
        """
        ...

    def find(self, path: str) -> RemoteDocument | None:
        """The document at `path`; `None` only when the provider says there is none. Of several
        with the name it is ours, when ours is among them."""
        ...

    def twins(self, path: str) -> int:
        """How many documents besides the one that `find` gave last had the name then."""
        ...

    def content_sha256(self, path: str) -> str:
        """Digest of the PDF inside the document, which handwriting does not change."""
        ...


class NasCopies(Protocol):
    def create(self, path: str, pdf: bytes) -> str:
        """Create the file: `written`, `exists` or a closed error code. Never replaces."""
        ...

    def read_back(self, path: str) -> tuple[str, str] | None:
        """`(version, sha256)` of the file as it now is, `None` when there is none."""
        ...


class EditionStore(Protocol):
    """The Meetings, read only, and the edition ledger. Every call is one transaction."""

    def occurrences(
        self, after: datetime, until: datetime, cursor: tuple[datetime, str] | None, limit: int
    ) -> Sequence[Occurrence]:
        """By start and id, every status, `after < start_at <= until`, past `cursor`."""
        ...

    def occurrence(self, meeting_id: str) -> Occurrence | None: ...

    def prep(self, meeting_id: str, version: int) -> tuple[str, datetime] | None: ...

    def own_addresses(self) -> tuple[str, ...]: ...

    def editions(self, meeting_ids: Sequence[str]) -> Sequence[Edition]:
        """In the order in which they were created."""
        ...

    def unsettled(self, since: datetime) -> Sequence[Edition]:
        """Every `sending` or `uncertain` edition that was sent, or is for a start, since."""
        ...

    def older_deliveries(self, meeting_ids: Sequence[str]) -> Sequence[NotebookDeliveryRecord]: ...

    def path_owner(self, remote_path: str) -> str | None:
        """The edition id that has this path, else the Meeting whose older delivery has it."""
        ...

    def insert(self, edition: Edition) -> bool:
        """`False` when the edition exists or another one has its path."""
        ...

    def replace(self, edition: Edition, expected_row_version: int) -> bool: ...

    def older_holds(
        self, meeting_ids: Sequence[str]
    ) -> Mapping[str, tuple[int, tuple[HeldRefresh, ...]]]:
        """What is held of notebooks that the older step delivered, with its row version."""
        ...

    def hold(
        self, edition: Edition, expected_row_version: int, live: Sequence[Notice],
        new: Collection[str],
    ) -> bool:  # fmt: skip
        """`replace`, and in the same transaction the outbox: the notices in `new` are added,
        and what waits there and is not in `live` is withdrawn."""
        ...

    def hold_older(
        self, edition: Edition, expected_row_version: int,
        older: Sequence[NotebookDeliveryRecord], live: Sequence[Notice], new: Collection[str],
    ) -> bool:  # fmt: skip
        """The same for a notebook of the older step, only while its rows are still `older`.
        Those rows are not changed. `expected_row_version` 0: nothing was held of it yet."""
        ...

    def notices(self, meeting_id: str) -> Sequence[Notice]: ...

    def begin_send(
        self,
        edition: Edition,
        expected_row_version: int,
        seen: Occurrence,
        older: Sequence[NotebookDeliveryRecord],
    ) -> bool:
        """`replace`, only while the Meeting and its prep head are still exactly `seen`, and
        the older step's rows for it are still exactly `older`.

        One transaction over one snapshot, under the Meeting's sending lock, which the older
        step takes too. What is stored after it is a later state: a new
        prep then becomes an update.
        """
        ...


@dataclass(frozen=True, slots=True)
class EditionSettings:
    folder: str
    policy: EditionPolicy = field(default_factory=EditionPolicy)
    tick_budget: timedelta = timedelta(seconds=90)
    #: The longest one create may take; never past the start.
    create_seconds: float = 45.0
    #: The template and renderer that coded notebooks were accepted with. `None`: none was.
    layout: LayoutIdentity | None = None
    #: The series of the standup. Once its notebook is delivered, or may be, there is never a
    #: second one and no update, whatever changes (owner, 2026-12-27).
    one_notebook_series: str = ""


# --------------------------------------------------------------------- the ledger


def _older(rows: Sequence[NotebookDeliveryRecord], start_at: datetime) -> Edition | None:
    """The older step's notebook as this Meeting's primary, delivered or possibly so."""
    delivered = [r for r in rows if r.status is NotebookDeliveryStatus.DELIVERED]
    unclear = [r for r in rows if not reached_no_cloud(r)]
    if not delivered and not unclear:
        return None
    row = max(delivered or unclear, key=lambda r: (r.prep_version_number, r.updated_at))
    path = row.remote_path or "/unknown"
    return Edition(
        edition_id=LEGACY_ID,
        meeting_id=row.meeting_id,
        phase=EditionPhase.PRIMARY,
        state=EditionState.LEGACY if delivered else EditionState.UNCERTAIN,
        reason="delivered_by_the_older_step" if delivered else "older_step_unresolved",
        parent_id=None,
        occurrence_version=0,
        schedule_digest="",
        start_at=start_at,
        prep_version=row.prep_version_number,
        prep_sha256=None,
        prep_run_id=None,
        cutoff_at=None,
        name=path.rpartition("/")[2],
        folder=path.rpartition("/")[0],
        nas_path="",
        nas_state="not_known",
        pdf_sha256=row.pdf_sha256 or "",
        pdf_bytes=0,
        page_count=row.page_count or 0,
        created_at=row.created_at,
        updated_at=row.updated_at,
        acknowledged_at=row.delivered_at,
        remote_id=row.remote_id,
    )


def editions_of(
    store: EditionStore,
    seen: Sequence[Occurrence],
    older_rows: Sequence[NotebookDeliveryRecord],
) -> Mapping[str, tuple[Edition, ...]]:
    """Every edition of these Meetings, an older notebook first."""
    ids = [occurrence.meeting_id for occurrence in seen]
    found: dict[str, list[Edition]] = {meeting_id: [] for meeting_id in ids}
    older: dict[str, list[NotebookDeliveryRecord]] = {}
    for row in older_rows:
        older.setdefault(row.meeting_id, []).append(row)
    holds = store.older_holds([*older]) if older else {}
    for occurrence in seen:
        first = _older(older.get(occurrence.meeting_id, ()), occurrence.start_at)
        if first is not None:
            row_version, kept = holds.get(occurrence.meeting_id, (0, ()))
            first = replace(first, row_version=row_version, held_refreshes=kept)
            found[occurrence.meeting_id].append(first)
    for edition in store.editions(ids):
        found[edition.meeting_id].append(edition)
    return {meeting_id: tuple(rows) for meeting_id, rows in found.items()}


def _changes_since(store: EditionStore, seen: Occurrence, last: Edition) -> Changes | None:
    """The current prep against the one `last` was built from; `None`: not to be read."""
    if last.prep_version == seen.prep_version:
        return Changes((), only_form=False)
    old = store.prep(seen.meeting_id, last.prep_version) if last.prep_version else None
    if old is None and last.prep_version:
        return None
    return compare_preps(None if old is None else old[0], seen.prep_markdown)


def read_status(
    store: EditionStore,
    policy: EditionPolicy,
    meeting_id: str,
    now: datetime,
    check: RefreshCheck | None = None,
    one_notebook_series: str = "",
) -> dict[str, object] | None:
    """The status of one Meeting. It reads the store and nothing else, and writes nothing."""
    seen = store.occurrence(meeting_id)
    if seen is None:
        return None
    editions = editions_of(store, (seen,), store.older_deliveries([meeting_id]))[meeting_id]
    sent = [edition for edition in editions if edition.state.possibly_sent]
    changes = _changes_since(store, seen, sent[-1]) if sent else None
    wanted = _wanted(seen, _own(store))
    answer = occurrence_status(
        seen,
        editions,
        policy,
        now,
        changes=changes,
        check=check,
        wanted=wanted,
        one_only=bool(one_notebook_series) and seen.meeting_series_id == one_notebook_series,
    )
    #: Who was told of what is held, and what still waits to be told.
    answer["notices"] = [
        {
            "ledger": notice.ledger and notice.ledger.value,
            "code": notice.content.get("code"),
            "milestone": notice.content.get("milestone"),
            "state": notice.state.value,
            "created_at": notice.created_at,
            "sent_at": notice.sent_at,
            "attempts": notice.attempts,
        }
        for notice in store.notices(meeting_id)
    ]
    return answer


def _own(store: EditionStore) -> frozenset[str]:
    return frozenset(address_match_key(address) for address in store.own_addresses())


def _wanted(seen: Occurrence, own: frozenset[str]) -> bool:
    """As the older step decides it: somebody other than the owner is invited."""
    return not is_cancelled(seen) and any(
        email is None or address_match_key(email) not in own for email in seen.attendee_emails
    )


def is_wanted(store: EditionStore, meeting_id: str) -> bool:
    """Whether this Meeting gets a notebook at all, by the rule of both steps."""
    seen = store.occurrence(meeting_id)
    return seen is not None and _wanted(seen, _own(store))


# -------------------------------------------------------------------- the service


@dataclass(frozen=True, slots=True)
class _Need:
    """One thing to do for one Meeting, and by when."""

    deadline: datetime
    kind: str  # a key of `_ORDER`
    meeting_id: str
    #: `None` only for `settle`, which needs nothing of the Meeting.
    seen: Occurrence | None = None
    edition: Edition | None = None
    phase: EditionPhase = EditionPhase.PRIMARY
    changes: Changes | None = None
    #: Every edition of the Meeting, and the one an update is compared with.
    editions: tuple[Edition, ...] = ()
    parent: Edition | None = None
    older: tuple[NotebookDeliveryRecord, ...] = ()


def _order(need: _Need) -> tuple[int, int, datetime, str]:
    """By kind; of what is only read back the least tried first; then by deadline."""
    tried = need.edition.attempts if need.kind == "settle" and need.edition is not None else 0
    return _ORDER[need.kind], tried, need.deadline, need.meeting_id


@dataclass(frozen=True, slots=True)
class EditionTick:
    """One tick. `queue` is what was needed when it began, `left` what it did not reach."""

    at: datetime
    read: int
    complete: bool
    queue: int
    left: int
    outcomes: Mapping[str, int]
    alerts: tuple[tuple[str, str], ...]
    seconds: Mapping[str, float]
    #: What an operator is told for the first time in this tick. Reported, never sent.
    notices: tuple[Mapping[str, object], ...] = ()


class MeetingNotebookEditions:
    def __init__(
        self,
        *,
        store: EditionStore,
        nas: NasCopies,
        pdf: NotebookPdfPort,
        provider: CreateOnlyProvider | None,
        settings: EditionSettings,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
        log: Callable[[Mapping[str, object]], None] = lambda fields: None,
        admit: Callable[[Occurrence], str | None] = lambda seen: None,
        delta: Callable[[Occurrence, Edition], Delta | None] = lambda seen, parent: None,
        expect: Callable[[Occurrence, LayoutIdentity], PrepBinding | None] = (
            lambda seen, pinned: None
        ),
        installed: Callable[[], LayoutIdentity | None] = lambda: None,
        ruling: Callable[[HeldRefresh], ComparisonRuling | None] = lambda held: None,
    ) -> None:
        #: An authorized comparison of the notebook's prep with the current one, if any.
        self._ruling = ruling
        #: What the job says of the prep it wrote, and what this process draws with.
        self._expect, self._installed = expect, installed
        self._admit = admit
        #: What the refresh that wrote this prep found, against the prep of that edition.
        self._delta = delta
        self._store = store
        self._nas = nas
        self._pdf = pdf
        self._provider, self._settings = provider, settings
        self._clock, self._monotonic, self._log = clock, monotonic, log
        self._paused_until: float | None = None
        self._seconds: dict[str, float] = {}
        #: Unexpected failures in this process by kind and Meeting: how many, and not
        #: before when.
        self._failed: dict[tuple[str, str], tuple[int, datetime]] = {}
        #: What has been compared: both prep versions never change.
        self._compared: dict[tuple[str, int, int], Changes] = {}

    # ---- the tick --------------------------------------------------------------

    def run(self) -> EditionTick:
        started, now = self._monotonic(), self._clock()
        self._seconds = {}
        seen, complete = self._read(now)
        older = self._store.older_deliveries([occurrence.meeting_id for occurrence in seen])
        editions = editions_of(self._store, seen, older)
        compared: dict[tuple[str, int, int], Changes] = {}
        own = _own(self._store)
        needs: list[_Need] = []
        alerts: list[tuple[str, str]] = [] if complete else [("roster_incomplete", "")]
        notices: list[Mapping[str, object]] = []
        for occurrence in seen:
            rows = editions[occurrence.meeting_id]
            wanted = _wanted(occurrence, own)
            sent = [row for row in rows if row.state.possibly_sent]
            changes = None
            if sent:
                pair = (occurrence.meeting_id, sent[-1].prep_version, occurrence.prep_version)
                changes = self._compared.get(pair)
                if changes is None:
                    changes = _changes_since(self._store, occurrence, sent[-1])
                if changes is not None:
                    compared[pair] = changes
                if wanted or (is_cancelled(occurrence) and sent[-1].held_refreshes):
                    mine = tuple(r for r in older if r.meeting_id == occurrence.meeting_id)
                    rows, told = self._held(occurrence, rows, sent[-1], changes, now, mine)
                    notices.extend(told)
            need = self._need(occurrence, rows, wanted, changes, now)
            if need is not None and need.kind == "send" and self._refused(occurrence):
                alerts.append(("prep_not_admitted", occurrence.meeting_id))
                need = None
            if need is not None:
                mine = tuple(row for row in older if row.meeting_id == occurrence.meeting_id)
                needs.append(replace(need, older=mine))
            answer = occurrence_status(
                occurrence,
                rows,
                self._settings.policy,
                now,
                changes=changes,
                wanted=wanted,
                one_only=self._has_only_one(occurrence),
            )
            words = answer["alerts"]
            assert isinstance(words, list)  # noqa: S101 - for the type checker
            alerts.extend((str(word), occurrence.meeting_id) for word in words)
        self._compared = compared
        inside = {occurrence.meeting_id for occurrence in seen}
        unsettled = {e.edition_id: e for e in self._store.unsettled(now - _READ_BACK_FOR)}
        for rows in editions.values():  # a Meeting moved far ahead
            unsettled.update({e.edition_id: e for e in rows if e.state.unsettled})
        unsettled.pop(LEGACY_ID, None)
        for edition in unsettled.values():
            if edition.meeting_id not in inside:
                alerts.append(("delivery_uncertain", edition.meeting_id))
            waits = UPLOAD_STALE if edition.state is EditionState.SENDING else timedelta(0)
            if _due(edition, now) and now - edition.updated_at >= waits:
                target = self._settings.policy.target(edition.phase, edition.start_at)
                needs.append(
                    _Need(target, "settle", edition.meeting_id, None, edition, edition.phase)
                )
        # A failure counts for as long as there is still the same thing to do.
        asked = {(need.kind, need.meeting_id) for need in needs}
        self._failed = {key: value for key, value in self._failed.items() if key in asked}
        for key, (_, not_before) in self._failed.items():
            alerts.append(("failing", key[1]))
            needs = [n for n in needs if (n.kind, n.meeting_id) != key or not_before <= now]
        if is_weekend(now):  # what was sent before is still looked after
            needs = [need for need in needs if need.kind != "send"]
        needs.sort(key=_order)
        self._timed("read", started)
        outcomes: dict[str, int] = {}
        done = 0
        paused = self._paused_until is not None and started < self._paused_until
        budget = started + self._settings.tick_budget.total_seconds()
        for need in needs:
            if self._monotonic() >= budget:
                break
            if paused and need.kind != "drop":
                continue
            outcome = self._do(need)
            done += 1
            code, _, reason = outcome.partition(":")
            outcomes[code] = outcomes.get(code, 0) + 1
            self._log(
                {
                    "event": f"notebook_editions.{code}",
                    "meeting_id": need.meeting_id,
                    "phase": need.phase.value,
                    "reason": reason or None,
                }
            )
            if reason in CIRCUIT_REASONS:
                self._paused_until = self._monotonic() + CIRCUIT_OPEN.total_seconds()
                paused = True
        if paused:
            alerts.append(("provider_paused", ""))
        return EditionTick(
            at=now,
            read=len(seen),
            complete=complete,
            queue=len(needs),
            left=len(needs) - done,
            outcomes=outcomes,
            alerts=tuple(alerts),
            seconds=dict(self._seconds),
            notices=tuple(notices),
        )

    # ---- a prep that is not on the tablet --------------------------------------

    def _held(
        self,
        seen: Occurrence,
        rows: tuple[Edition, ...],
        last: Edition,
        changes: Changes | None,
        now: datetime,
        older: tuple[NotebookDeliveryRecord, ...],
    ) -> tuple[tuple[Edition, ...], list[Mapping[str, object]]]:
        """Store what is held of the current prep, end what no longer is, and tell what is new.

        The rows as they then are, and the notices. Each notice is stored with its hold, in
        one transaction, whichever ledger has the notebook; `notebook_notices` tells it. Only
        one of two processes stores a row version.
        """
        gone = is_cancelled(seen)
        current = None if gone else self._current_hold(seen, last, changes, now)
        notices: list[Mapping[str, object]] = []
        after = []
        for row in rows:
            mine = current if row.edition_id == last.edition_id else None
            kept, news = _holds(row, mine, now, "meeting_cancelled" if gone else None)
            if kept == row.held_refreshes:
                after.append(row)
                continue
            fresh = self._store.occurrence(seen.meeting_id)
            changed = replace(row, held_refreshes=kept, row_version=row.row_version + 1)
            if fresh != seen or not self._store_hold(changed, row.row_version, news, older, now):
                after.append(row)  # something newer is there: the next tick reads it
                continue
            after.append(changed)
            for held, milestone in news:
                notice = notice_of(held, milestone)
                notices.append(notice)
                self._log(
                    {
                        "event": "notebook_editions.refresh_held",
                        **{k: v for k, v in notice.items() if k not in _NOT_LOGGED},
                    }
                )
        return tuple(after), notices

    def _store_hold(
        self,
        row: Edition,
        expected: int,
        news: Sequence[tuple[HeldRefresh, Milestone]],
        older: tuple[NotebookDeliveryRecord, ...],
        now: datetime,
    ) -> bool:
        legacy = row.edition_id == LEGACY_ID
        ledger = Ledger.OLDER if legacy else Ledger.EDITIONS
        new = [notice_id(ledger, held, milestone) for held, milestone in news]
        live = live_notices(ledger, row.held_refreshes, now)
        if legacy:
            return self._store.hold_older(row, expected, older, live, new)
        return self._store.hold(row, expected, live, new)

    def _current_hold(
        self, seen: Occurrence, last: Edition, changes: Changes | None, now: datetime
    ) -> HeldRefresh | None:
        policy = self._settings.policy
        held = held_refresh(seen, last, changes, policy, now)
        if held is None and changes is not None and changes.material:
            # A job that has just written it is read back within moments; nobody is told yet.
            at = seen.prep_recorded_at
            if self._refused(seen) is None or (at is not None and now - at < _READ_BACK_WITHIN):
                return None
            held = held_refresh(seen, last, changes, policy, now, admitted=False, refused=True)
        if held is None:
            return None
        known = stored_answer(seen, last)
        if known is not None and not known.is_open:
            return known
        if held.outcome is HeldOutcome.UNPROVEN_COMPARISON:
            held = held_refresh(
                seen,
                last,
                changes,
                policy,
                now,
                proven=self._delta(seen, last) is not None,
                admitted=self._refused(seen) is None,
            )
            assert held is not None  # noqa: S101 - the same question as above
        if held.outcome is HeldOutcome.UNPROVEN_COMPARISON:
            ruling = self._ruling(held)
            if ruling is not None and _rules(ruling, held, now):
                if ruling.kind is RefreshKind.VERIFIED_NO_CHANGE:
                    return replace(held, resolved_at=now, resolution=RULED_NO_CHANGE)
                held = replace(held, outcome=HeldOutcome.MATERIAL_CHANGE, reason="ruled_material")
        return held

    def _read(self, now: datetime) -> tuple[list[Occurrence], bool]:
        seen: list[Occurrence] = []
        cursor: tuple[datetime, str] | None = None
        until = now + self._settings.policy.opens
        for _ in range(_MAX_PAGES):
            page = self._store.occurrences(now - _JUST_STARTED, until, cursor, _PAGE)
            seen.extend(page)
            if len(page) < _PAGE:
                return seen, True
            cursor = (page[-1].start_at, page[-1].meeting_id)
        return seen, False

    def _has_only_one(self, seen: Occurrence) -> bool:
        series = self._settings.one_notebook_series
        return bool(series) and seen.meeting_series_id == series

    def _timed(self, stage: str, since: float) -> None:
        self._seconds[stage] = self._seconds.get(stage, 0.0) + self._monotonic() - since

    # ---- what a Meeting needs --------------------------------------------------

    def _need(
        self,
        seen: Occurrence,
        editions: Sequence[Edition],
        wanted: bool,
        changes: Changes | None,
        now: datetime,
    ) -> _Need | None:
        policy, meeting_id = self._settings.policy, seen.meeting_id
        unsent = [e for e in editions if not e.state.possibly_sent]
        waiting = next((e for e in unsent if e.state is not EditionState.OBSOLETE), None)
        drop = None if waiting is None else _Need(now, "drop", meeting_id, seen, waiting)
        if now >= seen.start_at:
            return drop if waiting is not None and waiting.state is EditionState.PLANNED else None
        if not wanted:
            return drop
        if any(e.state.unsettled for e in editions):
            # It holds the Meeting until it is read back. What was confirmed is still looked at.
            return self._recheck(seen, [e for e in editions if e.state.settled], now)
        sent = [e for e in editions if e.state.settled]
        phase = EditionPhase.UPDATE if sent else EditionPhase.PRIMARY
        if sent:
            if changes is None or not changes.material or self._has_only_one(seen):
                return drop or self._recheck(seen, sent, now)
        elif seen.prep_version == 0 and now < seen.start_at - policy.without_prep:
            return None
        if waiting is not None and _same_inputs(waiting, seen) and not self._ready(waiting, now):
            return self._recheck(seen, sent, now)  # an update that is held stops no look
        return _Need(
            policy.target(phase, seen.start_at),
            "send",
            meeting_id,
            seen,
            waiting,
            phase,
            changes,
            tuple(editions),
            sent[-1] if sent else None,
        )

    def _refused(self, seen: Occurrence) -> str | None:
        """Why its prep may not go out. A Meeting without prep has none to ask about."""
        return None if seen.prep_version == 0 else self._admit(seen)

    def _ready(self, waiting: Edition, now: datetime) -> bool:
        """Whether to try an unsent edition again although its inputs are the same."""
        if waiting.reason in _NO_PROVIDER:
            return self._provider is not None and self._provider.admitted
        if waiting.reason in _OTHER_LAYOUT:
            pinned = self._settings.layout
            return pinned is not None and self._installed() == pinned
        return _due(waiting, now)

    def _recheck(self, seen: Occurrence, sent: Sequence[Edition], now: datetime) -> _Need | None:
        ours = [e for e in sent if e.edition_id != LEGACY_ID and self._provider is not None]
        old = [
            e for e in ours if e.remote_checked_at is None or now - e.remote_checked_at >= _RECHECK
        ]
        if not old:
            return None
        oldest = min(old, key=lambda e: e.remote_checked_at or e.created_at)
        return _Need(
            seen.start_at, "recheck", seen.meeting_id, seen, oldest, oldest.phase, None, tuple(sent)
        )

    # ---- doing it --------------------------------------------------------------

    def _do(self, need: _Need) -> str:
        try:
            outcome = self._act(need)
        except Exception:
            # One Meeting never stops the others. What was stored before says what may exist.
            key = (need.kind, need.meeting_id)
            failures = self._failed.get(key, (0, None))[0] + 1
            self._failed[key] = (failures, self._clock() + backoff(failures))
            return "failed:internal_error"
        self._failed.pop((need.kind, need.meeting_id), None)
        return outcome

    def _act(self, need: _Need) -> str:
        edition, seen = need.edition, need.seen
        if need.kind == "settle" and edition is not None:
            return self._settle(edition)
        assert seen is not None  # noqa: S101 - every other kind has one
        if need.kind == "send":
            return self._send(need, seen)
        assert edition is not None  # noqa: S101 - every other kind has one
        if need.kind == "drop":
            if self._clock() >= seen.start_at:
                return self._keep(edition, EditionState.MISSED, "started")
            return self._keep(edition, EditionState.OBSOLETE, "not_wanted_any_more")
        return self._look_again(need, seen, edition)

    def _send(self, need: _Need, seen: Occurrence) -> str:
        now = self._clock()
        planned = self._plan(need, seen, now)
        if isinstance(planned, str):
            return planned
        edition, pdf = planned
        provider = self._provider
        if provider is None:
            return self._keep(edition, EditionState.HELD, "provider_not_configured")
        if not provider.admitted:
            return self._keep(edition, EditionState.HELD, UPLOAD_RULE_NOT_SET)
        since = self._monotonic()
        try:
            taken = provider.find(edition.remote_path)
        except NotebookDeliveryError as error:
            return self._later(edition, error.code)
        finally:
            self._timed("provider_check", since)
        if taken is not None:
            return self._keep(edition, EditionState.HELD, "name_taken")
        now = self._clock()
        if now >= seen.start_at:
            return self._keep(edition, EditionState.MISSED, "started")
        if self._refused(seen):
            return "changed_before_sending"
        sending = _moved(edition, EditionState.SENDING, "sending", now, possible_effect_at=now)
        if not self._store.begin_send(sending, edition.row_version, seen, need.older):
            return "changed_before_sending"
        left = (seen.start_at - self._clock()).total_seconds()
        if left <= 0:
            # The provider was not called, and this process knows it.
            return self._keep(sending, EditionState.MISSED, "started", possible_effect_at=None)
        unsure = self._create(provider, sending, pdf, min(left, self._settings.create_seconds))
        if isinstance(unsure, str):
            return unsure
        copied = self._copy(unsure, pdf)
        return self._settle(copied) if copied.acknowledged_at else f"uncertain:{copied.reason}"

    def _create(
        self, provider: CreateOnlyProvider, sending: Edition, pdf: bytes, seconds: float
    ) -> Edition | str:
        """The one call. The edition when the provider may have it, else what became of it."""
        since = self._monotonic()
        reason = "acknowledged"
        try:
            provider.create(
                sending.folder,
                sending.name,
                pdf,
                seconds=seconds,
            )
        except NotCreatedError as error:
            if error.code == "name_taken":
                return self._keep(sending, EditionState.HELD, "name_taken", possible_effect_at=None)
            return self._later(sending, error.code, possible_effect_at=None)
        except NotebookDeliveryError as error:
            reason = error.code
        except Exception:
            reason = "internal_error"
        finally:
            self._timed("create", since)
        now = self._clock()
        acknowledged = {"acknowledged_at": now} if reason == "acknowledged" else {}
        unsure = _moved(sending, EditionState.UNCERTAIN, reason, now, **acknowledged)
        if not self._store.replace(unsure, sending.row_version):
            return "changed_meanwhile"
        return unsure

    def _plan(self, need: _Need, seen: Occurrence, now: datetime) -> tuple[Edition, bytes] | str:
        """Build, check, name and store the edition."""
        parent = need.parent
        prep = "" if seen.prep_markdown is None else _sha256(seen.prep_markdown.encode())
        key = (
            edition_id(seen.meeting_id, need.phase)
            if parent is None
            else edition_id(seen.meeting_id, need.phase, parent.edition_id, prep)
        )
        if need.edition is not None and need.edition.edition_id != key:
            # An update that was never sent, for a prep that has been replaced since.
            self._keep(need.edition, EditionState.OBSOLETE, "newer_prep")
        old = next((e for e in need.editions if e.edition_id == key), None)
        since = self._monotonic()
        held: str | None = None
        layout: NotebookLayout | None = None
        pdf = b""
        failures: tuple[str, ...] = ()
        receipt: Mapping[str, object] | None = None
        for name in candidate_names(seen.meeting, need.phase, seen.prep_recorded_at, key):
            path = f"{self._settings.folder}/{name}"
            nas_path = f"{NAS_MEETINGS_FOLDER}/{name}.pdf"
            if self._path_free(path, seen.meeting_id, key):
                try:
                    layout, pdf, failures, receipt = self._made(
                        seen, need.phase, name, need.changes, parent
                    )
                except ContentHoldError as error:
                    held = error.code
                    break
                if self._nas_free(nas_path, _sha256(pdf)):
                    break
        else:
            return "held:no_free_name"
        self._timed("render", since)
        edition = Edition(
            edition_id=key,
            meeting_id=seen.meeting_id,
            phase=need.phase,
            state=EditionState.PLANNED,
            reason="planned",
            parent_id=None if parent is None else parent.edition_id,
            occurrence_version=seen.version,
            schedule_digest=schedule_digest(seen.meeting),
            start_at=seen.start_at,
            prep_version=seen.prep_version,
            prep_sha256=prep or None,
            prep_run_id=seen.prep_run_id,
            cutoff_at=seen.prep_recorded_at,
            name=name,
            folder=self._settings.folder,
            nas_path=nas_path,
            pdf_sha256=_sha256(pdf) if pdf else "",
            pdf_bytes=len(pdf),
            page_count=0 if layout is None else len(layout.pages),
            layout=receipt,
            created_at=now if old is None else old.created_at,
            updated_at=now,
            row_version=1 if old is None else old.row_version + 1,
            attempts=0 if old is None or not _same_inputs(old, seen) else old.attempts,
            events=(
                *(() if old is None else old.events),
                EditionEvent(now, EditionState.PLANNED, "planned"),
            ),
        )
        stored = (
            self._store.insert(edition)
            if old is None
            else self._store.replace(edition, old.row_version)
        )
        if not stored:
            return "changed_meanwhile"
        if held is not None:
            return self._keep(edition, EditionState.HELD, LAYOUT_PREFIX + held)
        if receipt is not None and receipt["warnings"]:
            return self._keep(edition, EditionState.HELD, f"{LAYOUT_PREFIX}degraded")
        if failures:
            return self._keep(edition, EditionState.HELD, "check_failed")
        return edition, pdf

    def _made(
        self,
        seen: Occurrence,
        phase: EditionPhase,
        name: str,
        changes: Changes | None,
        parent: Edition | None,
    ) -> tuple[NotebookLayout, bytes, tuple[str, ...], Mapping[str, object] | None]:
        """One notebook: its layout, its bytes, its failed checks and, of a prep with layout
        codes, its receipt. `ContentHoldError`: this prep gets none."""
        since = self._monotonic()
        coded = has_codes(seen.prep_markdown)
        admitted = self._admitted(seen) if coded and phase is EditionPhase.PRIMARY else None
        layout = build_edition(
            seen,
            phase,
            name,
            self._pdf.measure,
            changes=changes,
            parent=parent,
            delta=self._delta_since(seen, parent),
            brief=None if admitted is None else admitted[1],
        )
        pdf, failures = self._render(layout)
        if admitted is None:
            return layout, pdf, failures, None
        binding, text = admitted
        brief = check_brief(text, seen.meeting.title)
        took = self._monotonic() - since
        receipt = layout_receipt(binding, brief, layout, pdf, took)
        receipt = {**receipt, "run_content_sha256": seen.prep_run_content_sha256}
        return layout, pdf, failures, receipt

    def _admitted(self, seen: Occurrence) -> tuple[PrepBinding, str]:
        """The exact prep, observed now, and its brief: only as the job and the pins say."""
        pinned, found = self._settings.layout, self._installed()
        if pinned is None or found is None:
            raise ContentHoldError(NO_LAYOUT_IDENTITY)
        expected = self._expect(seen, pinned)
        if expected is None:
            raise ContentHoldError("no_job_wrote_it")
        body = seen.prep_markdown or ""
        observed = PrepBinding(
            meeting_id=seen.meeting_id,
            version_number=seen.prep_version,
            prep_version_id=seen.prep_version_id,
            prep_run_id=seen.prep_run_id,
            brief_sha256=seen.prep_brief_sha256,
            stored_body_sha256=_sha256(body.encode()),
            template_sha256=found.template_sha256,
            renderer_sha256=found.renderer_sha256,
        )
        brief = admitted_brief(expected, observed, body)
        check_brief(brief, seen.meeting.title)
        return observed, brief

    def _delta_since(self, seen: Occurrence, parent: Edition | None) -> Delta | None:
        return None if parent is None else self._delta(seen, parent)

    def _path_free(self, path: str, meeting_id: str, key: str) -> bool:
        owner = self._store.path_owner(path)
        return owner in (None, key, meeting_id)

    def _render(self, layout: NotebookLayout) -> tuple[bytes, tuple[str, ...]]:
        pdf = self._pdf.render(layout)
        failures = self._pdf.check(
            layout,
            pdf,
            pdf,
            expected_pages=4 + layout.detail_pages,
            page_size=(PAGE_WIDTH, PAGE_HEIGHT),
            regular=True,
        )
        return pdf, failures

    # ---- the NAS copy ----------------------------------------------------------

    def _nas_free(self, path: str, sha256: str) -> bool:
        """Whether nothing else has the name; a NAS that does not answer decides nothing."""
        try:
            found = self._nas.read_back(path)
        except Exception:
            return True
        return found is None or found[1] == sha256

    def _copy(self, edition: Edition, pdf: bytes) -> Edition:
        """Create the NAS copy and read it back. Its failure never stops the notebook."""
        since = self._monotonic()
        try:
            state, version = self._nas.create(edition.nas_path, pdf), None
            found = self._nas.read_back(edition.nas_path)
            if found is not None:
                version = found[0]
                state = "verified" if found[1] == edition.pdf_sha256 else "mismatch"
            elif state in ("written", "exists"):
                state = "absent"
        except Exception:
            state, version = "unavailable", None
        self._timed("nas", since)
        copied = replace(
            edition,
            row_version=edition.row_version + 1,
            nas_state=state,
            nas_version=version,
            nas_verified_at=self._clock() if state == "verified" else None,
        )
        return copied if self._store.replace(copied, edition.row_version) else edition

    def _copy_later(self, need: _Need, now: Occurrence, edition: Edition) -> Edition:
        """The copy that failed, from the edition's own prep.

        Only the very bytes that were sent are written. After a new title or time they
        cannot be built any more, and the copy stays missing, with its alert.
        """
        if edition.nas_state == "verified":
            return edition
        prep = self._store.prep(now.meeting_id, edition.prep_version)
        seen = replace(
            now,
            prep_version=edition.prep_version,
            prep_markdown=None if prep is None else prep[0],
            prep_recorded_at=None if prep is None else prep[1],
        )
        parent = next((e for e in need.editions if e.edition_id == edition.parent_id), None)
        changes = None if parent is None else _changes_since(self._store, seen, parent)
        try:
            # Of a coded prep only the current version can be bound again (`_admitted`).
            _, pdf, _, _ = self._made(seen, edition.phase, edition.name, changes, parent)
        except ContentHoldError:
            return edition
        return self._copy(edition, pdf) if _sha256(pdf) == edition.pdf_sha256 else edition

    # ---- reading back ----------------------------------------------------------

    def _look(self, edition: Edition) -> tuple[RemoteState, RemoteDocument | None, str, int]:
        """What the provider has at the edition's path, and how many others have its name: read
        only. A look that finds nothing out leaves the number as it was."""
        provider, twins = self._provider, edition.remote_twins
        if provider is None:
            return RemoteState.UNREADABLE, None, "provider_not_configured", twins
        since = self._monotonic()
        try:
            found = provider.find(edition.remote_path)
            twins = provider.twins(edition.remote_path)
            if found is None:
                return RemoteState.ABSENT, None, "not_there", twins
            if provider.content_sha256(edition.remote_path) != edition.pdf_sha256:
                return RemoteState.OTHER, found, "other_content", twins
            return RemoteState.PRESENT, found, "read_back", twins
        except NotebookDeliveryError as error:
            state = RemoteState.OTHER if error.code in _ANOTHER else RemoteState.UNREADABLE
            return state, None, error.code, twins
        except Exception:
            return RemoteState.UNREADABLE, None, "internal_error", twins
        finally:
            self._timed("read_back", since)

    def _settle(self, edition: Edition) -> str:
        """Confirm an edition that may have been sent, or leave it uncertain."""
        state, found, reason, twins = self._look(edition)
        now = self._clock()
        if state is RemoteState.PRESENT and found is not None:
            return self._keep(
                edition,
                EditionState.CONFIRMED,
                reason,
                remote_id=found.document_id,
                remote_version=found.version,
                remote_modified=found.modified_client,
                confirmed_at=now,
                **_counted(edition, twins, now),
                remote_state=state,
                remote_checked_at=now,
                next_attempt_at=None,
            )
        attempts = edition.attempts + 1
        return self._keep(
            edition,
            EditionState.UNCERTAIN,
            reason,
            **_counted(edition, twins, now),
            remote_state=state,
            remote_checked_at=now,
            attempts=attempts,
            next_attempt_at=now + backoff(attempts),
        )

    def _look_again(self, need: _Need, seen: Occurrence, edition: Edition) -> str:
        edition = self._copy_later(need, seen, edition)
        state, found, reason, twins = self._look(edition)
        if state is RemoteState.PRESENT and found is not None:
            same = (found.document_id, found.version, found.modified_client) == (
                edition.remote_id,
                edition.remote_version,
                edition.remote_modified,
            )
            state = RemoteState.PRESENT if same else RemoteState.CHANGED
            if found.document_id != edition.remote_id:
                state = RemoteState.OTHER
        now = self._clock()
        looked = replace(
            edition,
            row_version=edition.row_version + 1,
            remote_state=state,
            remote_checked_at=now,
            **_counted(edition, twins, now),
        )
        self._store.replace(looked, edition.row_version)
        return f"looked_again:{reason if state is RemoteState.UNREADABLE else state.value}"

    # ---- storing ---------------------------------------------------------------

    def _keep(self, edition: Edition, state: EditionState, reason: str, **changes: object) -> str:
        moved = _moved(edition, state, reason, self._clock(), **changes)
        if not self._store.replace(moved, edition.row_version):
            return "changed_meanwhile"
        return f"{state.value}:{reason}"

    def _later(self, edition: Edition, reason: str, **changes: object) -> str:
        """Nothing was sent: plan it again, with growing waits."""
        attempts = edition.attempts + 1
        return self._keep(
            edition,
            EditionState.PLANNED,
            reason,
            attempts=attempts,
            next_attempt_at=self._clock() + backoff(attempts),
            **changes,
        )


#: A log line has its own message.
_NOT_LOGGED: Final = frozenset({"message"})


def _rules(ruling: ComparisonRuling, held: HeldRefresh, now: datetime) -> bool:
    """Whether the ruling is on exactly these two texts, made when both were there."""
    since = held.prep_recorded_at
    return (
        (ruling.meeting_id, ruling.edition_id) == (held.meeting_id, held.edition_id)
        and held.prior_sha256 is not None
        and (ruling.prior_sha256, ruling.current_sha256) == (held.prior_sha256, held.prep_sha256)
        and bool(ruling.ruled_by.strip())
        and re.fullmatch("[0-9a-f]{64}", ruling.receipt_sha256) is not None
        and since is not None
        and since <= ruling.ruled_at <= now
    )


def _holds(
    row: Edition, current: HeldRefresh | None, now: datetime, ending: str | None = None
) -> tuple[tuple[HeldRefresh, ...], list[tuple[HeldRefresh, Milestone]]]:
    """The holds of one notebook with `current` as the one that stands, and what to tell."""
    kept: list[HeldRefresh] = []
    known = None
    for held in row.held_refreshes:
        if current is not None and held.same_as(current) and (held.is_open or not current.is_open):
            known = held
        elif held.is_open:
            why = "newer_prep"
            if current is not None and current.prep_sha256 == held.prep_sha256:
                why = RULED_NO_CHANGE if not current.is_open else "change_verified"
            elif current is None:
                why = ending or "nothing_held_any_more"
            kept.append(replace(held, resolved_at=now, resolution=why))
        else:
            kept.append(held)
    if current is None:
        return tuple(kept), []
    if known is not None:
        ended = current.resolved_at if known.is_open else known.resolved_at
        # Its times are the Meeting's present ones; when it was found and told stays. What was
        # told of a deadline or a start that has moved since was told of another moment.
        moved = {
            Milestone.DEADLINE: current.deadline_at != known.deadline_at,
            Milestone.START: current.start_at != known.start_at,
        }
        current = replace(
            current,
            found_at=known.found_at,
            told=tuple(one for one in known.told if not moved.get(one, False)),
            resolved_at=ended,
            resolution=current.resolution,
        )
    if not current.is_open:
        return (*kept, current), []
    due = [one for one in current.passed(now) if one not in current.told]
    current = replace(current, told=(*current.told, *due))
    return (*kept, current), [(current, due[-1])] if due else []


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _due(edition: Edition, now: datetime) -> bool:
    """A held edition is tried again only when its inputs change."""
    if edition.state in (EditionState.HELD, EditionState.MISSED):
        return False
    return edition.next_attempt_at is None or edition.next_attempt_at <= now


def _same_inputs(edition: Edition, seen: Occurrence) -> bool:
    return (
        edition.state is not EditionState.OBSOLETE
        and edition.prep_version == seen.prep_version
        and edition.schedule_digest == schedule_digest(seen.meeting)
    )


def _counted(edition: Edition, twins: int, now: datetime) -> dict[str, Any]:
    """More of them than before is news, also when it was as many once and somebody removed them."""
    more = twins > edition.remote_twins
    return {"remote_twins": twins, "remote_twins_at": now if more else edition.remote_twins_at}


def _moved(
    edition: Edition, state: EditionState, reason: str, at: datetime, **changes: object
) -> Edition:
    fields: dict[str, Any] = dict(changes)
    return replace(
        edition,
        state=state,
        reason=reason,
        updated_at=max(at, edition.created_at),
        row_version=edition.row_version + 1,
        events=(*edition.events, EditionEvent(at, state, reason)),
        **fields,
    )


# ------------------------------------------------------- the NAS, through the store


class WorkspaceCopies:
    """`NasCopies` over the files workspace. `locked` holds the workspace for one write."""

    def __init__(
        self, store: FileWorkspaceStore, locked: Callable[[Callable[[], str]], str]
    ) -> None:
        self._store, self._locked = store, locked

    def create(self, path: str, pdf: bytes) -> str:
        return self._locked(lambda: self._create(path, pdf))

    def _create(self, path: str, pdf: bytes) -> str:
        upload = issue_identifier(IdKind.FILE_UPLOAD)
        try:
            self._store.mkdir(path.rpartition("/")[0], parents=True)
        except FilesRefusal as refusal:
            if refusal.reason is not FilesReason.EXISTS:
                return refusal.reason.value
        try:
            self._store.begin_upload(upload)
            self._store.append_upload(upload, 0, (pdf,), limit=len(pdf))
            length, digest, staged = self._store.upload_digest(upload)
            if (length, digest) != (len(pdf), _sha256(pdf)):
                return "staged_mismatch"
            # Without `expected_version` the store creates and never replaces.
            self._store.publish_upload(
                upload, path, length=length, sha256=digest, staged_version=staged
            )
            return "written"
        except FilesRefusal as refusal:
            return refusal.reason.value
        finally:
            self._store.discard_upload(upload)

    def read_back(self, path: str) -> tuple[str, str] | None:
        try:
            found = self._store.stat(path, include_sha256=True)
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return None
            raise
        return found.version, found.sha256 or ""
