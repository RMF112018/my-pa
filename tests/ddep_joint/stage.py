"""MPI-DDEP 07: one packet's prep and its refresh, through the real parts, with mock effects.

Real: the dispatcher and its ledger, the claim, the common request's checks, the bridge, the
accepted handoff check, the commit, the notebook editions, the PDF and the files workspace, over
a throwaway database (`tests.ddep_integration.composition` refuses any other). Invented: the
Meeting, the native prep store, the wake and the notebook cloud. The brief is the worker's own
text; nothing here writes or repairs one.

The native mock keeps what the real one keeps: the brief and the footer of `render_prep_markdown`.
So the digest that was submitted and the digest of the stored text differ, as in My PA.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text

from my_pa.application.joint_research import (
    ChildSlots,
    Evidence,
    HistoricalCheck,
    Plan,
    PlanError,
    ResearchReceipts,
    Verdict,
    Window,
    check_historical,
    check_research,
    coverage_rows,
    digest,
    numbers_to_review,
    stored,
)
from my_pa.application.joint_research_bridge import (
    Earlier,
    assignment_of,
    parent_attempt,
    prep_items,
    to_handoff,
)
from my_pa.application.prep_dispatch import NativePrepVersion
from my_pa.application.prep_handoff import Accepted, NoWrite, PriorPrep, Refused, check_handoff
from my_pa.application.prep_worker import ClaimKeeper
from my_pa.application.research_admission import admit_research
from my_pa.domain.meeting.notebook_edition import EditionPhase, EditionState
from my_pa.domain.meeting.prep import PrepItemInput, PrepRunRequest, render_prep_markdown
from my_pa.domain.meeting.prep_dispatch import Phase, PrepJob
from my_pa.domain.meeting.prep_roster import EligibilityRules
from my_pa.domain.meeting.refresh_result import RefreshResult
from tests.ddep_integration.composition import PRINCIPAL, Composition, NativeMock
from tests.ddep_integration.open_items import held_to
from tests.ddep_joint.authority import simulated_authority
from tests.ddep_joint.packets import MINUTE, Packet, iso, observe, request_for
from tests.ddep_joint.receipts import simulated
from tests.ddep_joint.restate import restated
from tests.ddep_joint.returns import Records, ReturnError, read_return, records

RULES = EligibilityRules(excluded_series_titles=frozenset(), excluded_titles=frozenset())


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


#: The last line of the first preps that were frozen before COR-04. Kept for their replay only.
_FROZEN_FOOTER = "\n\n_Prep run: 0 items, 0 expected to be discussed (prep_render_v3)._"


class FooterNative(NativeMock):
    """Stores the text as My PA renders it, and answers with both digests."""

    #: The structured items of the brief that is submitted next; `None`: as it was frozen.
    items: tuple[PrepItemInput, ...] | None = None

    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT version_number, content_markdown, content_sha256, recorded_at"
                    " FROM knowledge.meeting_prep_versions"
                    " WHERE principal_id = :me AND meeting_id = :id ORDER BY 1"
                ),
                {"me": PRINCIPAL, "id": meeting_id},
            ).all()
        return tuple(
            NativePrepVersion(r[0], sha(r[1].rpartition("\n\n_Prep run:")[0].encode()), r[3], r[2])
            for r in rows
        )

    def submit(self, meeting_id: str, digest: str) -> None:
        brief = self.desk[digest]
        if self.items is None:
            self.desk[digest] = brief + _FROZEN_FOOTER
        else:
            run = PrepRunRequest(meeting_id, None, None, self.items, brief)
            self.desk[digest] = render_prep_markdown(run, expected_known=run.expected_count > 0)
        try:
            super().submit(meeting_id, digest)
        finally:
            self.desk[digest] = brief


@dataclass
class Done:
    """What became of one attempt. `outcome` is the dispatcher's own word, or who refused."""

    packet_id: str
    outcome: str
    reasons: tuple[str, ...] = ()
    request: Mapping[str, Any] = field(default_factory=dict)
    records: Records | None = None
    evidence: Evidence | None = None
    sidecar: Mapping[str, Any] = field(default_factory=dict)
    #: The one result of a refresh, as every later step was given it.
    compared: RefreshResult | None = None
    envelope: Mapping[str, Any] | None = None
    review: tuple[tuple[str, str], ...] = ()
    #: In a restatement: numbers of a claim that its first statement did not have, or had.
    changed_numbers: tuple[tuple[str, str], ...] = ()
    mechanical_seconds: dict[str, float] = field(default_factory=dict)
    child: dict[str, Any] = field(default_factory=dict)


class Stage:
    """One Meeting from its first claim on. Its refresh needs its first prep in the same stage."""

    def __init__(
        self, url: str, root: Path, first: Packet, slots: ChildSlots | None = None,
        as_frozen: bool = False,
    ) -> None:  # fmt: skip
        """`as_frozen`: the first prep is stored with the receipt and last line that it had when
        the refresh workers were given it. Their returns are pinned to those bytes."""
        self.as_frozen = as_frozen
        #: What the controller and the reader are said to have recorded. Invented, as all here.
        self.receipts: Callable[[Records, Evidence], ResearchReceipts | None] = simulated
        #: Only for the runs of before the receipts: judged again, and never written.
        self.historical = False
        assert first.phase is Phase.INITIAL
        root.mkdir(parents=True, exist_ok=True)
        self.first = first
        start = first.entry().start_at
        self.comp = Composition(url, root, start - 300 * MINUTE, RULES)
        self.comp.native = FooterNative(self.comp.engine, self.comp.clock)
        self.comp.restart()  # the dispatcher takes the other native store
        self.slots = slots or ChildSlots(limit=1)
        self.used: set[str] = set()
        self.earlier: Earlier | None = None
        self.prior: PriorPrep | None = None
        self.prior_ids: tuple[str, dict[str, Any]] | None = None
        self._put(first)

    def _put(self, packet: Packet) -> None:
        entry, at = packet.entry(), self.comp.clock.now
        with self.comp.engine.begin() as connection:
            if entry.meeting_series_id is not None:
                connection.execute(
                    text(
                        "INSERT INTO knowledge.meeting_series (meeting_series_id, principal_id,"
                        " title, created_at, updated_at) VALUES (:id, :me, :title, :at, :at)"
                    ),
                    {"id": entry.meeting_series_id, "me": PRINCIPAL, "title": entry.title,
                     "at": at},
                )  # fmt: skip
            connection.execute(
                text(
                    "INSERT INTO knowledge.meetings (meeting_id, principal_id, meeting_series_id,"
                    " title, start_at, end_at, timezone_name, status, version, created_at,"
                    " updated_at) VALUES (:id, :me, :series, :title, :start, :end, :zone,"
                    " 'scheduled', 1, :at, :at)"
                ),
                {"id": entry.meeting_id, "me": PRINCIPAL, "series": entry.meeting_series_id,
                 "title": entry.title, "start": entry.start_at, "end": entry.end_at,
                 "zone": entry.timezone_name, "at": at},
            )  # fmt: skip
            for n, email in enumerate(("owner@example.com", "other@example.com")):
                connection.execute(
                    text(
                        "INSERT INTO knowledge.meeting_attendees (attendee_id, principal_id,"
                        " meeting_id, email_normalized, added_at)"
                        " VALUES (:id, :me, :meeting, :email, :at)"
                    ),
                    {"id": f"matt_{n}" + entry.meeting_id[5:], "me": PRINCIPAL,
                     "meeting": entry.meeting_id, "email": email, "at": at},
                )  # fmt: skip

    # ---- the request -------------------------------------------------------------------

    def request(self, packet: Packet) -> dict[str, Any]:
        """The one that this packet's worker gets. For a refresh, only after the first prep."""
        entry = self.comp.roster.occurrence(packet.meeting_id)
        assert entry is not None
        prior = None
        if packet.phase is Phase.REFRESH:
            if self.prior is None or self.prior_ids is None:
                raise PlanError(["no_first_prep"])
            receipt_id, synthesis_pin = self.prior_ids
            assert self.prior.source_cutoff_at is not None
            prior = {
                "occurrence_id": self.prior.occurrence_id, "prep_run_id": self.prior.prep_run_id,
                "prep_version": str(self.prior.prep_version),
                "body_sha256": self.prior.body_sha256,
                "source_cutoff_at": iso(self.prior.source_cutoff_at),
                "receipt_sha256": self.prior.receipt_sha256,
                "primary_edition_id": self.prior.primary_edition_id,
                "synthesis_pin": synthesis_pin, "receipt_id": receipt_id,
            }  # fmt: skip
        return request_for(packet, prior, occurrence_version=entry.version)

    # ---- one attempt -------------------------------------------------------------------

    def _claim(self, packet: Packet, token: str) -> tuple[ClaimKeeper, PrepJob]:
        """Step until this packet's job is offered, and claim it."""
        comp = self.comp
        while comp.clock.now < packet.cutoff:
            comp.tick()
            got = ClaimKeeper.claim(comp.dispatch, token, monotonic=comp.monotonic)
            if got is not None:
                assert got[1].phase is packet.phase and got[1].meeting_id == packet.meeting_id
                return got
            comp.notebooks()
            comp.clock.now += MINUTE
        raise RuntimeError("the job was not offered before the cutoff")

    def run(
        self, packet: Packet, answer: bytes, body: bytes | None,
        before: tuple[bytes, bytes | None] | None = None,
    ) -> Done:  # fmt: skip
        """`answer` is RETURN.json as the worker left it, `body` its PREP.md or `None`.

        `before`: the same two of the return that this one restates. Its time counts too.
        """
        comp, since = self.comp, time.monotonic()
        plan = Plan.freeze(self.request(packet))
        done = Done(packet.packet_id, "not_claimed", request=plan.request)
        token = comp.token()
        keeper, job = self._claim(packet, token)
        run_id = f"{packet.packet_id}-{job.job_id[-6:]}-{job.attempt}"
        asked = assignment_of(
            plan, job, descriptors=packet.descriptors, run_id=run_id,
            synthesis_revision=1 if job.phase is Phase.INITIAL else 2, prior=self.prior,
        )  # fmt: skip
        old = self.as_frozen and job.phase is Phase.INITIAL
        if old:
            # The start that the stage once made up. It stands in the receipt that was frozen.
            since_then = packet.cutoff - timedelta(days=3650)
            lanes = tuple(replace(lane, coverage_start_at=since_then) for lane in asked.lanes)
            asked = replace(asked, lanes=lanes)
        parent = parent_attempt(job)
        comp.clock.now = max(comp.clock.now, packet.cutoff)
        try:
            given = read_return(answer, packet, plan)
            again = None
            if given.get("restatement") or before is not None:
                if before is None:
                    raise ReturnError("the return that it restates is not given")
                families = {f"{s['source_id']}@{s['version']}": s["family"]
                            for s in packet.document["sources"]}  # fmt: skip
                again = restated(before[0], answer, before[1], body, families, packet.excluded)
                done.changed_numbers = again.review
            made = done.records = records(
                given, packet, plan, parent, restating=again.seconds if again else 0.0
            )
        except (ReturnError, PlanError, ValueError) as error:
            return self._refuse(done, keeper, job, token, "return_unreadable", (str(error),))
        if again is not None and again.faults:
            return self._refuse(done, keeper, job, token, "restatement", again.faults)
        if made.shape:
            return self._refuse(done, keeper, job, token, "shape", made.shape)
        # One worker reads all lanes one after the other, so it takes one child slot.
        child = str(given["attempt_id"])
        lane = min(cell.lane for cell in plan.cells())
        why = self.slots.start(child, parent, lane, plan, comp.clock.now, live=keeper.go_on())
        if why is not None:
            return self._refuse(done, keeper, job, token, "child_not_started", (why,))
        while comp.clock.now < made.finished and keeper.go_on():
            comp.clock.now = min(made.finished, comp.clock.now + MINUTE)
        took = self.slots.finish(child, comp.clock.now)
        done.child = {"attempt_id": child, "parent": parent, "seconds": took.total_seconds(),
                      "limit": self.slots.limit, "most_at_once": self.slots.most}  # fmt: skip
        if not keeper.go_on():
            return self._refuse(done, keeper, job, token, "claim_lost", (str(keeper.stopped),))
        done.evidence = evidence = observe(packet, plan.request, packet.cutoff)
        reasons = self._judge(made, evidence, parent)
        self.used |= {report["attempt_id"] for report in made.reports}
        done.review = numbers_to_review(made.reports, packet.texts())
        entry = comp.roster.occurrence(job.meeting_id)
        assert entry is not None
        bridged = to_handoff(
            made.plan, job=job, entry=entry, asked=asked, fixture_id=f"07-{packet.packet_id}",
            reports=made.reports, synthesis=made.synthesis, evidence=evidence, reasons=reasons,
            body=body, earlier=self.earlier, set_aside=made.set_aside,
        )  # fmt: skip
        done.sidecar, done.envelope = bridged.sidecar, bridged.envelope
        done.compared = bridged.compared
        if bridged.envelope is None:
            return self._refuse(done, keeper, job, token, "refused_by_bridge", bridged.reasons)
        history = comp.native.history(job.meeting_id)
        initial = None
        if job.phase is Phase.REFRESH:
            rows = comp.ledger.latest_revision(job.meeting_id)
            initial = next(row for row in rows if row.phase is Phase.INITIAL)
        verdict = check_handoff(
            bridged.envelope, assignment=asked, job=job, entry=entry,
            head=history[-1] if history else None, initial=initial,
            roster_receipts={packet.roster_receipt["sha256"]}, now=comp.clock.now,
            body=bridged.body, compared=bridged.compared,
            items=None if bridged.body is None else held_to(
                bridged.body, None, entry.timezone_name, entry.start_at, entry.title),
        )  # fmt: skip
        if isinstance(verdict, NoWrite):
            said = (verdict.reason, *reasons)
            return self._refuse(done, keeper, job, token, verdict.kind, said)
        if isinstance(verdict, Refused):
            return self._refuse(done, keeper, job, token, "refused_by_handoff", verdict.reasons)
        assert isinstance(verdict, Accepted)
        if bridged.body is not None:
            comp.native.desk[sha(bridged.body)] = bridged.body.decode()
            comp.native.items = None if old else prep_items(made.plan, made.synthesis)
        outcome = keeper.commit(verdict.draft)
        done.outcome = "unanswered" if outcome is None else outcome.value
        done.mechanical_seconds["checks_and_commit"] = time.monotonic() - since
        since = time.monotonic()
        self._notebooks(packet)
        done.mechanical_seconds["notebook"] = time.monotonic() - since
        if job.phase is Phase.INITIAL:
            self._remember(packet, made, evidence, bridged.body, run_id)
        return done

    def _judge(
        self, made: Records, evidence: Evidence, parent: str | None
    ) -> Verdict | HistoricalCheck:
        """The product's own way to a finished result, over simulated stores."""
        records = (made.plan, made.reports, made.synthesis, evidence)
        now = self.comp.clock.now
        if self.historical:
            return check_historical(
                *records, parent_attempt_id=parent, used_attempts=self.used, now=now
            )
        receipts = self.receipts(made, evidence)
        if receipts is None:
            return check_research(
                *records, parent_attempt_id=parent, used_attempts=self.used, now=now
            )
        reads, stores = simulated_authority(made, evidence, receipts)
        return admit_research(
            *records, reads=reads, authority=stores, parent_attempt_id=parent,
            used_attempts=self.used, now=now,
        )  # fmt: skip

    def _refuse(
        self, done: Done, keeper: ClaimKeeper, job: PrepJob, token: str, what: str,
        reasons: Sequence[str],
    ) -> Done:  # fmt: skip
        """Nothing is written and nobody tries again by itself."""
        done.outcome, done.reasons = what, tuple(reasons)
        if keeper.may_work:
            self.comp.dispatch.give_up(job.job_id, token)
        return done

    def _notebooks(self, packet: Packet) -> None:
        """Let the notebook step run as it would until the refresh, or until the start."""
        comp, start = self.comp, packet.entry().start_at
        last = start - (100 if packet.phase is Phase.INITIAL else 30) * MINUTE
        while comp.clock.now < last:
            comp.notebooks()
            comp.clock.now += 5 * MINUTE

    def _remember(
        self, packet: Packet, made: Records, evidence: Evidence, body: bytes | None, run_id: str
    ) -> None:
        rows = self.comp.ledger.latest_revision(packet.meeting_id)
        first = next(row for row in rows if row.phase is Phase.INITIAL)
        if first.prep_version is None or first.body_sha256 is None or body is None:
            return
        self.earlier = Earlier(evidence, packet.cutoff, body, made.reports)
        self.prior = PriorPrep(
            occurrence_id=packet.meeting_id, prep_run_id=run_id,
            prep_version=first.prep_version, body_sha256=first.body_sha256,
            source_cutoff_at=first.evidence_cutoff, receipt_sha256=first.coverage_receipt,
            primary_edition_id=self.comp.primary_of(packet.meeting_id),
        )  # fmt: skip
        pinned = made.reports[-1]["link"]["request_pin"]["path"].rpartition("/")[0]
        data = stored(made.synthesis)
        self.prior_ids = (f"coverage-{run_id}", {
            "workspace_id": "mcp", "path": f"{pinned}/synthesis.json",
            "version": f"sha256:{sha(data)}", "sha256": sha(data), "bytes": len(data),
        })  # fmt: skip

    # ---- what is there at the end --------------------------------------------------------

    def notebooks(self) -> list[dict[str, Any]]:
        """Every edition, its link and its page file's digest. The tablet is never known."""
        rows = []
        for edition in self.comp.store.editions([self.first.meeting_id]):
            there = self.comp.cloud.docs.get(edition.remote_path)
            rows.append(
                {
                    "edition_id": edition.edition_id, "phase": edition.phase.value,
                    "state": edition.state.value, "parent": edition.parent_id,
                    "prep_version": edition.prep_version, "prep_sha256": edition.prep_sha256,
                    "pdf_sha256": edition.pdf_sha256, "name": edition.name,
                    "mock_cloud_sha256": None if there is None else sha(there.pdf),
                    "device": "unknown",
                }
            )  # fmt: skip
        return rows

    def pdf(self, phase: EditionPhase) -> bytes | None:
        for edition in self.comp.store.editions([self.first.meeting_id]):
            if edition.phase is phase and edition.state is EditionState.CONFIRMED:
                return self.comp.cloud.docs[edition.remote_path].pdf
        return None

    def stored_brief(self) -> str:
        return self.comp._head_body(self.first.meeting_id)

    def save(self, done: Done, folder: Path, body: bytes | None) -> None:
        """Every record of one attempt, as its own file and by its own bytes."""
        folder.mkdir(parents=True)
        parts: dict[str, object] = {"request": done.request, "crosswalk": done.sidecar}
        if done.envelope is not None:
            attempt = {"number": done.envelope["attempt"]["number"], "claim_token": "withheld"}
            parts["handoff_envelope"] = {**done.envelope, "attempt": attempt}
        if done.records is not None:
            parts["synthesis"] = done.records.synthesis
            for n, extension in enumerate(done.records.plan.extensions, 1):
                parts[f"extension_{n}"] = extension
            for report in done.records.reports:
                parts[f"{report['lane']}.{report['phase']}"] = report
        if done.compared is not None:
            parts["refresh_result"] = asdict(done.compared)
        if done.records is not None and done.evidence is not None:
            parts["coverage_crosswalk"] = coverage_rows(
                done.records.plan, done.records.reports, done.evidence
            )
        if done.evidence is not None:
            parts["source_receipts"] = json.loads(json.dumps(evidence_document(done.evidence)))
        for name, record in parts.items():
            (folder / f"{name}.json").write_bytes(stored(record))
        if body is not None:
            (folder / "submitted_brief.md").write_bytes(body)
        result = {
            "packet_id": done.packet_id, "outcome": done.outcome, "reasons": list(done.reasons),
            "numbers_to_review": [list(row) for row in done.review],
            "numbers_changed_since_the_first_return": [list(r) for r in done.changed_numbers],
            "child": done.child,
            "worker_seconds": None if done.records is None else done.records.seconds,
            "mechanical_seconds": done.mechanical_seconds, "notebooks": self.notebooks(),
            "effects": "simulated; no native, provider or device call",
        }  # fmt: skip
        (folder / "result.json").write_text(json.dumps(result, indent=1) + "\n")


def evidence_document(evidence: Evidence) -> dict[str, Any]:
    def plain(value: object) -> object:
        if isinstance(value, Window):
            return [None if at is None else iso(at) for at in value]
        return iso(value) if isinstance(value, datetime) else value

    def row(one: Any) -> dict[str, object]:  # noqa: ANN401
        return {name: plain(getattr(one, name)) for name in one.__slots__}

    document = {
        "schema": "mpi-ddep-07-source-receipts-v1",
        "made_by": "independent reader (packets.observe)",
        "request_sha256": evidence.request_sha256,
        "receipts": [row(one) for one in evidence.receipts],
        "enumerations": [row(one) for one in evidence.enumerations],
    }  # fmt: skip
    return {**document, "sha256": digest(json.loads(json.dumps(document)))}
