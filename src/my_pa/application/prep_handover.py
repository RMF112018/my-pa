"""MPI-DDEP SI-02/SI-03: from a claimed job and its finished research to a commit.

This is the one way for research to become a prep. It composes what each part decides alone:

1. `assign`: what this attempt is asked for, from the frozen plan and the ledgers, before any
   work begins. Nothing of the worker is in it.
2. `hand_over`: the reader's own evidence, the receipts (`admit_research`), what the brief says
   of tracked items against the project's register, the bridge, the check of the layout and the
   hand-over check. Then the brief is laid on the desk and the claim's keeper commits it.

**A brief is made here, from a document of bound parts** (`brief_document`). A Markdown text that
somebody wrote is never taken. What is made is then held to the register as well (`brief_items`),
with the titles and questions of the prep's items and the change pages of an update. The register
is the one that applies to the Meeting by My PA's own row: its project's, also an empty one, or
the record that the Meeting is of no project. One that could not be read, or that changed after the
reading, writes nothing. A change after the last look here is caught by the write itself
(`prep_write`).

**The independent reader judges the finished brief as a whole** (`brief_reading`). `to_read`
makes it for the reader exactly as the hand-over will, and writes nothing. Without a judgement of
these very bytes in this attempt, nothing is laid for the write.

Whoever did the research supplies `Research`. Everything that is believed comes from a port
that the research side cannot write to: the controller's and the reader's stores, the
independent reader and the register. A port that is not there is a refusal, not a pass.

Whether research about a real Meeting may pass at all is the owner's approval (`real_research`).
`gate` is asked at the admission, at the hand-over check, and by the write itself (`prep_write`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from my_pa.application.brief_document import (
    Judgements,
    Projection,
    project,
    project_delta,
    texts_of,
)
from my_pa.application.brief_items import ItemCheck, check_items
from my_pa.application.brief_reading import SUBJECT, ToRead
from my_pa.application.joint_research import Evidence, Plan, Verdict, digest
from my_pa.application.joint_research_bridge import (
    Bridged,
    Earlier,
    assignment_of,
    parent_attempt,
    to_handoff,
)
from my_pa.application.meeting_notebook_delivery import NotebookPdfPort
from my_pa.application.notebook_preflight import LayoutCheck, check_layout
from my_pa.application.open_items import OpenItems, OpenItemsError, admitted_items
from my_pa.application.prep_dispatch import Draft, NativePrepVersion
from my_pa.application.prep_handoff import (
    Assignment,
    NoWrite,
    PriorPrep,
    Refused,
    check_handoff,
)
from my_pa.application.prep_worker import ClaimKeeper
from my_pa.application.real_research import INVENTED, Gate
from my_pa.application.research_admission import Authority, admit_research
from my_pa.application.research_basis import earlier_bytes
from my_pa.domain.meeting.notebook import NotebookMeeting
from my_pa.domain.meeting.notebook_binding import LayoutIdentity
from my_pa.domain.meeting.notebook_edition import Edition, EditionPhase, EditionState
from my_pa.domain.meeting.notebook_enriched import has_codes
from my_pa.domain.meeting.prep_dispatch import JobState, Phase, PrepJob
from my_pa.domain.meeting.prep_roster import RosterEntry
from my_pa.domain.meeting.prep_sources import (
    RegisterReading,
    SubmitRefusedError,
    no_register_id,
    register_id,
)
from my_pa.domain.meeting.prep_write import PrepWriteOrder, items_sha256
from my_pa.domain.meeting.refresh_result import Delta

__all__ = [
    "BriefDesk",
    "HandoverResult",
    "IndependentReader",
    "OpenItemRegister",
    "PrepHandover",
    "RegisterReading",
    "Research",
    "ResearchBook",
]


class OpenItemRegister(Protocol):
    def for_meeting(self, meeting_id: str, project_id: str | None) -> RegisterReading:
        """Read only, for the project that the Meeting is of; `project_id` is what the request
        says. `OpenItemsError` when that differs, or when it was not read completely."""
        ...


class IndependentReader(Protocol):
    def read_sources(self, request: Mapping[str, Any], cutoff: datetime) -> Evidence:
        """What this reader itself found for the request. It opens every source."""
        ...


class ResearchBook(Protocol):
    """What must outlast a process: which attempts were used, and what a refresh follows."""

    def used_attempts(self) -> Collection[str]: ...

    def use(self, attempt_ids: Collection[str]) -> bool:
        """All of them, now. `False`: one had been used, perhaps a moment ago by another."""
        ...

    def earlier(self, meeting_id: str) -> Earlier | None:
        """Of the first prep of this Meeting. The write itself stored it (`prep_write`)."""
        ...


class BriefDesk(Protocol):
    def lay(self, order: PrepWriteOrder) -> None:
        """Where the native write finds what this attempt may store."""
        ...


class Jobs(Protocol):
    def latest_revision(self, meeting_id: str) -> Sequence[PrepJob]: ...


class Meetings(Protocol):
    def occurrence(self, meeting_id: str) -> RosterEntry | None: ...


class History(Protocol):
    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]: ...


class Notebooks(Protocol):
    def editions(self, meeting_ids: Sequence[str]) -> Sequence[Edition]: ...


@dataclass(frozen=True, slots=True)
class Research:
    """What the research side left of one attempt. None of it is believed by itself."""

    plan: Plan
    reports: Sequence[Mapping[str, Any]]
    synthesis: Mapping[str, Any]
    #: The read receipts as they were handed in.
    reads: Sequence[Mapping[str, Any]] = ()
    #: The brief as a document of bound parts. `None`: nothing is to be written.
    document: bytes | None = None
    #: A Markdown text, if one is handed in as well. It may only be what the document makes.
    body: bytes | None = None
    set_aside: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class HandoverResult:
    """`outcome` is the dispatcher's own word, or the part that refused."""

    outcome: str
    reasons: tuple[str, ...] = ()
    bridged: Bridged | None = None
    evidence: Evidence | None = None
    open_items: OpenItems | None = None


@dataclass(frozen=True, slots=True)
class _Ready:
    """Checked to the end. `to_read` is `None` when no brief is to be written."""

    draft: Draft
    bridged: Bridged
    evidence: Evidence
    judged: Judgements
    plan: Plan
    reports: tuple[Mapping[str, Any], ...]
    proof: str
    items: OpenItems | None = None
    to_read: ToRead | None = None
    document_sha256: str = ""

    def said(self, outcome: str, *why: str) -> HandoverResult:
        return HandoverResult(outcome, why, self.bridged, self.evidence, self.items)


def is_basis_of(earlier: Earlier | None, first: PrepJob) -> bool:
    """Whether this is what the first prep was made from, as it was written."""
    if earlier is None:
        return False
    if first.state is not JobState.VERIFIED:
        return True  # it wrote nothing, so what was there before it still stands
    return hashlib.sha256(earlier.submitted).hexdigest() == first.submitted_digest


def _said_digest(record: Assignment | Delta) -> str:
    said = json.dumps(asdict(record), sort_keys=True, default=str)
    return hashlib.sha256(said.encode()).hexdigest()


def default_run_id(job: PrepJob) -> str:
    return f"prep-{job.job_id}-{job.attempt}"


@dataclass
class PrepHandover:
    jobs: Jobs
    meetings: Meetings
    native: History
    notebooks: Notebooks
    authority: Authority
    reader: IndependentReader
    book: ResearchBook
    desk: BriefDesk
    pdf: NotebookPdfPort
    clock: Callable[[], datetime]
    #: The digests of the roster receipts that the dispatcher's side itself holds for a job.
    roster_receipts: Callable[[PrepJob], Collection[str]]
    #: `None`: there is no register, and no brief is written.
    register: OpenItemRegister | None = None
    #: The template and renderer that were accepted, and those of this process.
    pinned: LayoutIdentity | None = None
    installed: LayoutIdentity | None = None
    run_id: Callable[[PrepJob], str] = default_run_id
    gate: Gate = INVENTED

    # ---- before the work ---------------------------------------------------------------

    def primary_of(self, meeting_id: str) -> str | None:
        """The primary notebook that was read back from the cloud, or `None`: not known."""
        for edition in self.notebooks.editions([meeting_id]):
            if edition.phase is EditionPhase.PRIMARY and edition.state is EditionState.CONFIRMED:
                return edition.edition_id
        return None

    def prior_of(self, job: PrepJob) -> PriorPrep | None:
        """The prep that a refresh follows, from the ledger and the notebooks alone."""
        first = self._initial(job)
        if first is None or first.prep_version is None or first.body_sha256 is None:
            return None
        return PriorPrep(
            occurrence_id=first.meeting_id,
            prep_run_id=self.run_id(first),
            prep_version=first.prep_version,
            body_sha256=first.body_sha256,
            source_cutoff_at=first.evidence_cutoff,
            receipt_sha256=first.coverage_receipt,
            primary_edition_id=self.primary_of(first.meeting_id),
        )

    def assign(
        self, job: PrepJob, plan: Plan, descriptors: Mapping[tuple[str, str], str]
    ) -> Assignment:
        return assignment_of(
            plan,
            job,
            descriptors=descriptors,
            run_id=self.run_id(job),
            synthesis_revision=1 if job.phase is Phase.INITIAL else 2,
            prior=self.prior_of(job),
        )

    def _initial(self, job: PrepJob) -> PrepJob | None:
        if job.phase is not Phase.REFRESH:
            return None
        rows = self.jobs.latest_revision(job.meeting_id)
        return next((row for row in rows if row.phase is Phase.INITIAL), None)

    # ---- after the work ----------------------------------------------------------------

    def admit(self, research: Research, evidence: Evidence, parent: str | None) -> Verdict:
        return admit_research(
            research.plan,
            research.reports,
            research.synthesis,
            evidence,
            reads=research.reads,
            authority=self.authority,
            parent_attempt_id=parent,
            used_attempts=self.book.used_attempts(),
            now=self.clock(),
            gate=self.gate,
        )

    def hand_over(
        self, keeper: ClaimKeeper, job: PrepJob, asked: Assignment, research: Research
    ) -> HandoverResult:
        """Once for one attempt. On a refusal nothing is written and the claim is handed back."""
        ready = self._checked(job, asked, research, use=True)
        result = ready if isinstance(ready, HandoverResult) else self._send(keeper, job, ready)
        if keeper.may_work and keeper.stopped is None:
            keeper.leave(result.outcome)
        return result

    def to_read(self, job: PrepJob, asked: Assignment, research: Research) -> ToRead | None:
        """The finished brief, for the independent reader. It uses no attempt and writes nothing.
        `None`: there is none, because something else would refuse it or nothing has changed."""
        ready = self._checked(job, asked, research, use=False)
        return None if isinstance(ready, HandoverResult) else ready.to_read

    def _send(self, keeper: ClaimKeeper, job: PrepJob, ready: _Ready) -> HandoverResult:
        read, items = ready.to_read, ready.items
        if read is not None:
            assert items is not None  # noqa: S101 - for the type checker
            reading = ready.judged.whole(read.subject)
            if reading is None:
                return ready.said("brief", "brief_not_read")
            plan = ready.plan
            try:
                now = self._register(job, plan)
            except OpenItemsError as error:
                return ready.said("open_items", error.reason)
            if f"{now.source_id}@{now.version}" != items.record_key:
                return ready.said("open_items", "register_changed")
            basis = None
            if job.phase is Phase.INITIAL:
                reports = ready.reports
                basis = earlier_bytes(Earlier(ready.evidence, plan.cutoff, read.body, reports))
            try:
                self.desk.lay(
                    PrepWriteOrder(
                        job_id=job.job_id,
                        attempt=job.attempt,
                        meeting_id=job.meeting_id,
                        project_id=plan.request["binding"]["project_id"],
                        meeting_version=ready.draft.source_version,
                        register_id=now.source_id,
                        register_version=now.version,
                        body=read.body,
                        items=read.items,
                        document_sha256=ready.document_sha256,
                        assignment_sha256=str(read.subject["assignment_sha256"]),
                        request_sha256=plan.chain[0],
                        evidence_sha256=str(read.subject["evidence_sha256"]),
                        proof_sha256=ready.proof,
                        request_id=plan.request["request_id"],
                        reading_sha256=reading,
                        judgements=tuple(sorted(ready.judged.used)),
                        basis=basis,
                    )
                )
            except SubmitRefusedError as error:
                return ready.said("refused_by_desk", error.reason)
        outcome = keeper.commit(ready.draft)
        return ready.said("unanswered" if outcome is None else outcome.value)

    def _checked(
        self, job: PrepJob, asked: Assignment, research: Research, *, use: bool
    ) -> HandoverResult | _Ready:
        """Everything but the reading and the write. `use`: the attempts count as used now."""
        plan = research.plan
        evidence = self.reader.read_sources(plan.request, plan.cutoff)
        reasons = self.admit(research, evidence, parent_attempt(job))
        if job.phase is Phase.REFRESH and not self._basis_stands(job):
            return HandoverResult("handoff", ("nothing_to_compare_with",))
        if use and not self.book.use({str(report["attempt_id"]) for report in research.reports}):
            reasons = reasons.and_also("attempt_used_before")
        entry = self.meetings.occurrence(job.meeting_id)
        if entry is None:
            return HandoverResult("source_unavailable", evidence=evidence)
        items: OpenItems | None = None
        checked: ItemCheck | None = None
        layout: LayoutCheck | None = None
        made = Projection(None)
        judged = self._judgements(plan, evidence)
        body: bytes | None = None
        given = research.document
        if given is None and research.body is not None:
            return HandoverResult("brief", ("brief_without_a_document",), evidence=evidence)
        if job.phase is Phase.REFRESH and given is None:
            # "Nothing has changed" is also said of the brief that stands.
            earlier = self.book.earlier(job.meeting_id)
            if earlier and research.synthesis.get("result_kind") == "verified_no_change":
                body = earlier.submitted
        if body is not None or given is not None:
            try:
                items = self._open_items(job, plan, evidence)
            except OpenItemsError as error:
                return HandoverResult("open_items", (error.reason,), evidence=evidence)
            # The brief is read on the day of the Meeting, where the Meeting is.
            zone = entry.timezone_name
            read_on = entry.start_at.astimezone(ZoneInfo(zone)).date()
            if given is not None:
                made = project(
                    given, plan=plan, reports=research.reports, answered=self._answered(research),
                    register=items, judged=judged, title=entry.title, zone=zone, today=read_on,
                )  # fmt: skip
                if research.body is not None and research.body != made.body:
                    made = replace(
                        made, body=None, reasons=(*made.reasons, "brief_is_not_its_document")
                    )
                if made.body is None and reasons.proof is None:
                    why = (*reasons, *made.reasons)
                    return HandoverResult(
                        "refused_by_bridge", why, evidence=evidence, open_items=items
                    )
                if made.body is None:
                    return HandoverResult(
                        "brief", made.reasons, evidence=evidence, open_items=items
                    )
                body = made.body
                beside = check_items(texts_of(made.items), items, evidence, zone, read_on)
                if beside.reasons:
                    why = tuple(f"the_items_of_the_prep:{one}" for one in beside.reasons)
                    return HandoverResult("brief", why, evidence=evidence, open_items=items)
            assert body is not None  # noqa: S101 - for the type checker
            checked = check_items(body, items, evidence, zone, read_on, entry.title)
            if given is None and checked.reasons:
                why = tuple(f"the_brief_that_stands:{reason}" for reason in checked.reasons)
                return HandoverResult("open_items", why, evidence=evidence, open_items=items)
            if given is not None and has_codes(body.decode()):
                layout = self._layout(entry, research, made)
        bridged = to_handoff(
            plan,
            job=job,
            entry=entry,
            asked=asked,
            fixture_id=asked.run_id,
            reports=research.reports,
            synthesis=research.synthesis,
            evidence=evidence,
            reasons=reasons,
            body=made.body,
            earlier=self.book.earlier(job.meeting_id) if job.phase is Phase.REFRESH else None,
            set_aside=research.set_aside,
            layout=layout,
            items=checked,
        )

        def said(outcome: str, why: Sequence[str] = ()) -> HandoverResult:
            return HandoverResult(outcome, tuple(why), bridged, evidence, items)

        if bridged.envelope is None:
            return said("refused_by_bridge", bridged.reasons)
        history = self.native.history(job.meeting_id)
        answer = check_handoff(
            bridged.envelope,
            assignment=asked,
            job=job,
            entry=entry,
            head=history[-1] if history else None,
            initial=self._initial(job),
            roster_receipts=self.roster_receipts(job),
            now=self.clock(),
            body=bridged.body,
            compared=bridged.compared,
            layout=layout if bridged.body is not None else None,
            items=checked if bridged.body is not None else None,
            gate=self.gate,
        )
        if isinstance(answer, NoWrite):
            return said(answer.kind, (answer.reason, *reasons))
        if isinstance(answer, Refused):
            exact = [
                f"{name}:{why}"
                for name, one in (("items", checked), ("layout", layout))
                if name in answer.reasons and one is not None
                for why in one.reasons
            ]
            return said("refused_by_handoff", (*answer.reasons, *exact))
        draft = answer.draft
        proof, reports = reasons.proof or "", tuple(research.reports)
        if bridged.body is None:
            return _Ready(draft, bridged, evidence, judged, plan, reports, proof, items)
        assert items is not None  # noqa: S101 - for the type checker
        if draft.delta is not None:
            earlier = self.book.earlier(job.meeting_id)
            delta, faults = project_delta(
                draft.delta, plan=plan, reports=research.reports, register=items,
                judged=judged, zone=zone, today=read_on,
                standing=b"" if earlier is None else earlier.submitted,
            )  # fmt: skip
            if delta is not None:
                beside = check_items(texts_of((), delta), items, evidence, zone, read_on)
                faults = beside.reasons
            if faults:
                return said("brief", [f"the_change_pages:{one}" for one in faults])
            draft = replace(draft, delta=delta)
        subject = {
            "schema": SUBJECT,
            "job_id": job.job_id,
            "attempt": job.attempt,
            "phase": job.phase.value,
            "run_id": asked.run_id,
            "assignment_sha256": _said_digest(asked),
            "request_sha256": plan.chain[0],
            "scope_ids": sorted(plan.scopes),
            "cutoff_at": plan.cutoff.isoformat(),
            "meeting_id": job.meeting_id,
            "meeting_version": draft.source_version,
            "register": items.record_key,
            "evidence_sha256": digest(sorted(r.key for r in evidence.receipts)),
            "document_sha256": made.document_sha256,
            "brief_sha256": hashlib.sha256(bridged.body).hexdigest(),
            "items_sha256": items_sha256(made.items),
            # Each part with its topic, its claims and their places, and each topic's heading.
            "parts_sha256": digest([list(made.bound), dict(made.sections)]),
            # What the reader said of each text, in the change pages too.
            "judgements_sha256": digest(sorted(judged.used)),
            "layout_sha256": None if layout is None else digest(layout.record),
            "changes_sha256": None if draft.delta is None else _said_digest(draft.delta),
        }
        to_read = ToRead(subject, bridged.body, made.items, draft.delta, made.bound)
        return _Ready(
            draft,
            bridged,
            evidence,
            judged,
            plan,
            reports,
            proof,
            items,
            to_read,
            made.document_sha256,
        )

    def _basis_stands(self, job: PrepJob) -> bool:
        first = next(
            (j for j in self.jobs.latest_revision(job.meeting_id) if j.phase is Phase.INITIAL),
            None,
        )
        return first is not None and is_basis_of(self.book.earlier(job.meeting_id), first)

    def _judgements(self, plan: Plan, evidence: Evidence) -> Judgements:
        request = plan.request["request_id"]
        return Judgements(
            plan,
            evidence,
            self.authority.judgements(request),
            self.authority.roster(request),
            self.clock(),
        )

    @staticmethod
    def _answered(research: Research) -> list[str]:
        """In the plan's own order, so that page 1 has it too."""
        done = {
            result["topic_id"]
            for result in research.synthesis["topic_results"]
            if result["disposition"] == "complete"
        }
        return [t["topic_id"] for t in research.plan.topics if t["topic_id"] in done]

    def _register(self, job: PrepJob, plan: Plan) -> RegisterReading:
        """The register that applies to the Meeting, now."""
        project_id = plan.request["binding"]["project_id"]
        if self.register is None:
            raise OpenItemsError("no_project_register")
        found = self.register.for_meeting(job.meeting_id, project_id)
        wanted = no_register_id(job.meeting_id) if project_id is None else register_id(project_id)
        if found.source_id != wanted:
            raise OpenItemsError("register_of_another_project")
        return found

    def _open_items(self, job: PrepJob, plan: Plan, evidence: Evidence) -> OpenItems:
        """From the register, and only as the reader found it too."""
        found = self._register(job, plan)
        return admitted_items(
            found.record, found.source_id, found.version, evidence, plan.cutoff, found.passages
        )

    def _layout(self, entry: RosterEntry, research: Research, made: Projection) -> LayoutCheck:
        assert made.body is not None  # noqa: S101 - for the type checker
        meeting = NotebookMeeting(
            entry.meeting_id, entry.title, entry.start_at, entry.end_at, entry.timezone_name
        )
        return check_layout(
            made.body,
            meeting,
            self.pdf,
            pinned=self.pinned,
            installed=self.installed,
            topics=self._answered(research),
            sections=made.sections,
            claims=[claim for report in research.reports for claim in report["claims"]],
        )
