"""MPI-DDEP 07 SI-02: the service as the product composes it, with fake outside ports only.

Two processes over one throwaway database, as it would be: the `cycles` plane, whose steps come
from `apps.worker.prep_notebook_steps`, and a worker, which composes the same parts and hands
its research over through `PrepHandover`. Nothing here is a second composition. Real are
the native write and the commit lock. Fake are the
notebook cloud, the sink of the notices, and the owner's, controller's and reader's stores.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import apps.worker as worker
from sqlalchemy import Connection, Engine, text

from my_pa.application.joint_research import Evidence, Plan
from my_pa.application.joint_research_bridge import Earlier, parent_attempt
from my_pa.application.meeting_notebook_delivery import NotebookSettings
from my_pa.application.notebook_notices import NotToldError
from my_pa.application.open_items import OpenItemsError
from my_pa.application.prep_handover import HandoverResult, Research
from my_pa.application.prep_worker import ClaimKeeper
from my_pa.application.prep_write import PrepWriter, store_prep
from my_pa.application.research_admission import Kept, Roster
from my_pa.application.research_stores import StoredBook
from my_pa.bootstrap.communications_ingest import ingest_unit_of_work
from my_pa.bootstrap.meeting_notebooks import notebook_settings
from my_pa.bootstrap.prep_notebooks import (
    PrepNotebooks,
    PrepPorts,
    ResearchPorts,
    compose_prep_notebooks,
)
from my_pa.bootstrap.prep_ownership import ownership, settings_sha256
from my_pa.bootstrap.settings import Settings
from my_pa.domain.meeting.notebook_binding import LayoutIdentity
from my_pa.domain.meeting.prep_dispatch import Phase, PrepJob
from my_pa.domain.meeting.prep_roster import Ownership
from my_pa.domain.meeting.prep_write import PrepWriteOrder
from my_pa.infrastructure.jobs.cycle_scheduler import single_flight
from my_pa.infrastructure.meeting_notebooks.edition_rmapi import make_attempt_store
from my_pa.infrastructure.meeting_notebooks.render import layout_identity
from my_pa.infrastructure.persistence.prep_service import SqlResearchBook
from my_pa.infrastructure.persistence.prep_sources import SqlNativePrep, SqlOpenItemRegister
from my_pa.infrastructure.persistence.prep_watch import EnrollmentCheck, SqlEnrollments
from tests.ddep_integration.composition import PRINCIPAL, Editions
from tests.ddep_integration.enriched import RunNative
from tests.ddep_joint.authority import CONTROLLER, OWNER, READER, Stores, simulated_authority
from tests.ddep_joint.documents import Reader, texts_of
from tests.ddep_joint.packets import MINUTE, Packet, observe, place_text
from tests.ddep_joint.receipts import simulated
from tests.ddep_joint.returns import records
from tests.ddep_joint.stage import Stage
from tests.meeting_notebook_fixtures import required_notebook_fonts

EXCLUSIONS = json.dumps({"titles": [], "series_titles": []})
FOLDER = "/Synthetic/Editions"


class WatchedWriter(PrepWriter):
    """My PA's own protected write, with a count of what was laid and what was tried."""

    def __init__(self, engine: Engine, mock: RunNative) -> None:
        write = partial(
            store_prep, principal_id=PRINCIPAL, wait_ms=10_000,
            reading=lambda unit, order: self.reading_of(order),
            judged=lambda unit, order: self.judged_of(order),
        )  # fmt: skip
        preps = SqlNativePrep(engine, PRINCIPAL)
        super().__init__(ingest_unit_of_work(engine), PRINCIPAL, preps, write)
        self.engine, self.mock = engine, mock
        self.desk: dict[str, PrepWriteOrder] = {}
        self.sent: list[str] = []
        self.before_write: Callable[[], object] = lambda: None
        #: The simulated reader's own store, asked in the write as the product's is.
        self.reading_of: Callable[[PrepWriteOrder], bytes | None] = lambda order: None
        self.judged_of: Callable[[PrepWriteOrder], bool] = lambda order: False

    def lay(self, order: PrepWriteOrder) -> None:
        super().lay(order)
        self.desk[order.body_sha256] = order

    def submit_job(self, job: PrepJob, expected_head: int) -> None:
        self.before_write()
        super().submit_job(job, expected_head)
        self.sent.append(job.job_id)

    def write(self, connection: Connection, meeting_id: str, body: str) -> None:
        """What another writer leaves."""
        self.mock.write(connection, meeting_id, body)


@dataclass
class Told:
    """A sink that keeps what it was told, by the id of the notice."""

    told: dict[str, Mapping[str, object]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    refuses: bool = False
    loses_answer: bool = False

    def tell(self, notice_id: str, content: Mapping[str, object]) -> None:
        self.calls.append(notice_id)
        if self.refuses:
            raise NotToldError("sink_down")
        self.told[notice_id] = content
        if self.loses_answer:
            raise TimeoutError

    def find(self, notice_id: str) -> bool | None:
        return notice_id in self.told


@dataclass
class ResearchSide:
    """The stores of the owner, controller and reader, and the book. All in memory."""

    packet: Packet | None = None
    stores: Stores | None = None
    register: SqlOpenItemRegister | None = None
    used: set[str] = field(default_factory=set)
    #: Where the write itself stored what a refresh is compared with.
    book: StoredBook | None = None
    known_rosters: set[str] = field(default_factory=set)

    # Authority
    def roster(self, request_id: str) -> Roster | None:
        return None if self.stores is None else self.stores.roster(request_id)

    def capture(self, sha256: str) -> Kept | None:
        return None if self.stores is None else self.stores.capture(sha256)

    def kept_reads(self, request_id: str) -> Sequence[Kept]:
        return () if self.stores is None else self.stores.kept_reads(request_id)

    def authorizations(self, request_id: str) -> Sequence[Kept]:
        return () if self.stores is None else self.stores.authorizations(request_id)

    def policy(self, policy_id: str, revision: int) -> Kept | None:
        return None if self.stores is None else self.stores.policy(policy_id, revision)

    def approval(self, reference: str) -> Kept | None:
        return None if self.stores is None else self.stores.approval(reference)

    def judgements(self, request_id: str) -> Sequence[Kept]:
        return () if self.stores is None else self.stores.judgements(request_id)

    # IndependentReader
    def read_sources(self, request: Mapping[str, Any], cutoff: datetime) -> Evidence:
        """The packet's files, and for the register's sources the register itself."""
        assert self.packet is not None
        found = observe(self.packet, request, cutoff)
        project = request["binding"]["project_id"]
        try:
            read = self.register.for_meeting(self.packet.meeting_id, project)  # type: ignore[union-attr]
            own = {one.key: one for one in read.receipts}
        except (OpenItemsError, AttributeError):
            return found
        rows = [
            replace(one, places=(*one.places, *own[one.key].places))
            if one.key in own and own[one.key].content_sha256 == one.content_sha256
            else one
            for one in found.receipts
        ]
        return replace(found, receipts=tuple(rows))

    # ResearchBook
    def used_attempts(self) -> Collection[str]:
        return self.used

    def use(self, attempt_ids: Collection[str]) -> bool:
        new = not self.used & set(attempt_ids)
        self.used |= set(attempt_ids)
        return new

    def earlier(self, meeting_id: str) -> Earlier | None:
        return None if self.book is None else self.book.earlier(meeting_id)

    def reading_of(self, order: PrepWriteOrder) -> bytes | None:
        """As `SqlPrepWrites.reading`: the last judgement, if it is the one of the order."""
        last = self.judgements(order.request_id)[-1:]
        return next((one.body for one in last if one.sha256 == order.reading_sha256), None)

    def judged_of(self, order: PrepWriteOrder) -> bool:
        """As `SqlPrepWrites.judged`: each of them is still there."""
        there = {one.sha256 for one in self.judgements(order.request_id)}
        return set(order.judgements) <= there


def service_settings(url: str, root: Path, series: str, **changes: object) -> Settings:
    attempts = root / "attempts"
    if not attempts.exists():
        attempts.mkdir(parents=True)
        (root / "store_id").write_text(make_attempt_store(attempts))
    files = root / "workspace"
    files.mkdir(exist_ok=True)
    pinned = layout_identity(required_notebook_fonts())
    values: dict[str, object] = {
        "prep_dispatch_enabled": True, "notebook_editions_enabled": True,
        "prep_dispatch_exclusions": EXCLUSIONS, "prep_enrolled_series_ids": series,
        "notebook_editions_folder": FOLDER, "notebook_editions_folder_id": "synthetic-folder",
        "notebook_editions_attempts_dir": str(attempts),
        "notebook_editions_attempts_store_id": (root / "store_id").read_text(),
        "notebook_editions_template_sha256": pinned.template_sha256,
        "notebook_editions_renderer_sha256": pinned.renderer_sha256,
        "meeting_notebooks_rmapi_config": "/nonexistent/synthetic-credential",
        "meeting_notebooks_font_dir": str(Path(required_notebook_fonts().regular).parent),
        "files_workspace_root": str(files), "files_workspace_id": "mcp",
        "files_disk_reserve_bytes": 0,
    }  # fmt: skip
    return Settings(database_url=url, **{**values, **changes})  # type: ignore[arg-type]


def enroll(engine: Engine, settings: Settings, series: str, at: datetime, *why: str) -> None:
    """A stored check of the series, passed unless a reason is given. What a real check asks
    for is tested in `test_prep_watch`."""
    with engine.begin() as link:  # somebody has each part of the research; the names are invented
        for name, part in ((OWNER, "owner"), (CONTROLLER, "controller"), (READER, "reader")):
            link.execute(
                text("INSERT INTO knowledge.research_role_members (principal_id, member, part)"
                     " SELECT :me, :n, :part WHERE NOT EXISTS (SELECT 1 FROM"
                     " knowledge.research_role_members WHERE member = :n)"),
                {"me": PRINCIPAL, "n": name, "part": part},
            )  # fmt: skip
    SqlEnrollments(engine, PRINCIPAL).record(
        EnrollmentCheck(series, settings_sha256(settings), why, at)
    )


def owned(stage: Service, settings: Settings | None = None) -> NotebookSettings:
    """The older step's settings, as its composition makes them."""
    of = settings or stage.settings
    return notebook_settings(
        of, lambda: ownership(of, stage.comp.engine, PRINCIPAL, stage.comp.clock())
    )


class Service(Stage):
    """A `Stage` whose parts are the product's. `production` leaves out every fake port."""

    def __init__(
        self, url: str, root: Path, first: Packet, *, production: bool = False,
        register: bool = False,
    ) -> None:  # fmt: skip
        super().__init__(url, root / "stage", first)
        assert first.series_id is not None
        self.url, self.folder, self.production = url, root, production
        self.settings = service_settings(url, root, first.series_id)
        self.native = WatchedWriter(self.comp.engine, RunNative(self.comp.engine, self.comp.clock))
        self.comp.native = self.native  # type: ignore[assignment]
        project = first.document["occurrence"]["project_id"]
        with self.comp.engine.begin() as link:
            link.execute(
                text("UPDATE knowledge.meetings SET project_id = (SELECT project_id FROM"
                     " knowledge.projects WHERE project_id = :p) WHERE meeting_id = :id"),
                {"p": project, "id": first.meeting_id},
            )  # fmt: skip
        self.sink, self.side = Told(), ResearchSide()
        self.side.book = StoredBook(SqlResearchBook(self.comp.engine, PRINCIPAL))
        self.native.reading_of = self.side.reading_of
        self.native.judged_of = self.side.judged_of
        if register:
            self.side.register = SqlOpenItemRegister(self.comp.engine, PRINCIPAL)
        self.lines: list[dict[str, Any]] = []
        enroll(self.comp.engine, self.settings, self.series, self.comp.clock.now)
        self.new_process()

    def ports(self) -> PrepPorts:
        comp = self.comp
        # The clock is the test's in both cases: it reaches nothing outside.
        still = PrepPorts(clock=comp.clock, monotonic=comp.monotonic, token=comp.token)
        if self.production:
            return replace(still, store=Editions(comp.engine, PRINCIPAL, self.owned_now))
        side = self.side
        return replace(
            still, native=self.native, provider=comp.cloud,
            sink=self.sink, store=Editions(comp.engine, PRINCIPAL, self.owned_now),
            research=ResearchPorts(
                authority=side, reader=side, book=side, desk=self.native,
                roster_receipts=lambda job: side.known_rosters,
            ),
        )  # fmt: skip

    def owned_now(self) -> Ownership:
        return ownership(self.settings, self.comp.engine, PRINCIPAL, self.comp.clock())

    @property
    def series(self) -> str:
        assert self.first.series_id is not None
        return self.first.series_id

    def new_process(self) -> None:
        """Both processes start again; only the database, the files and the outside remain."""
        ports = self.ports()
        self.parts: PrepNotebooks = compose_prep_notebooks(
            self.settings, self.comp.engine, PRINCIPAL, ports=ports, log=self.lines.append
        )
        self.steps = worker.prep_notebook_steps(self.settings, self.comp.engine, PRINCIPAL, ports)
        comp = self.comp
        comp.dispatch, comp.ledger = self.parts.dispatch, self.parts.ledger
        comp.store = self.parts.store  # type: ignore[assignment]
        comp.tick = lambda: self.plane("prep_dispatch")  # type: ignore[method-assign]
        comp.notebooks = lambda: self.plane(  # type: ignore[method-assign]
            "notebook_editions", "notebook_notices"
        )

    def plane(self, *names: str) -> None:
        """One turn of the plane's own steps, each under its own lock."""
        for step in self.steps:
            if not names or step.name in names:
                with single_flight(self.comp.engine, key=step.lock_key) as mine:
                    assert mine and step.run_once()

    def claim(self, packet: Packet) -> tuple[ClaimKeeper, PrepJob]:
        return self._claim(packet, self.comp.token())

    def serve(
        self, packet: Packet, given: Mapping[str, Any], document: bytes | None,
        body: bytes | None = None,
        spoil: Any = id, receipts: Any = simulated,  # noqa: ANN401
        judge: Callable[[Reader], object] = id,
        judge_whole: Callable[[Reader, Mapping[str, object] | None], object] | None = None,
    ) -> HandoverResult:  # fmt: skip
        """One attempt, from the claim to the last notebook step. `spoil` changes the stores,
        `judge` what the reader keeps of the texts, `judge_whole` what it says of the
        finished brief (that it stands, unless given), `body` is a Markdown text beside them."""
        request = self.request(packet)
        plan = Plan.freeze(request)
        keeper, job = self.claim(packet)
        handover = self.parts.handover
        assert handover is not None
        self.side.packet = packet
        asked = handover.assign(job, plan, packet.descriptors)
        made = records(given, packet, plan, parent_attempt(job))
        assert made.shape == ()
        self.comp.clock.now = max(self.comp.clock.now, packet.cutoff)
        while self.comp.clock.now < made.finished and keeper.go_on():
            self.comp.clock.now = min(made.finished, self.comp.clock.now + MINUTE)
        evidence = self.side.read_sources(plan.request, packet.cutoff)
        reads, self.side.stores = simulated_authority(
            made, evidence, receipts(made, evidence), spoil
        )
        reader = Reader(made.plan, evidence, self._words(packet))
        reader.read(made.reports, texts_of(made.plan, document))
        judge(reader)
        self.side.stores.judged = reader.kept
        self.side.known_rosters.add(packet.roster_receipt["sha256"])
        research = Research(
            made.plan, made.reports, made.synthesis, reads, document, body, made.set_aside or {}
        )
        finished = handover.to_read(job, asked, research)
        subject = None if finished is None else finished.subject
        if judge_whole is not None:
            judge_whole(reader, subject)
        elif subject is not None:
            reader.judge_whole(subject, self.comp.clock.now)
        said = handover.hand_over(keeper, job, asked, research)
        last = packet.entry().start_at - (100 if packet.phase is Phase.INITIAL else 30) * MINUTE
        while self.comp.clock.now < last:
            self.plane()
            self.comp.clock.now += 5 * MINUTE
        if packet.phase is Phase.INITIAL and said.evidence is not None:
            kept = self.side.earlier(packet.meeting_id)
            written = None if kept is None else kept.submitted
            self._remember(packet, made, said.evidence, written, handover.run_id(job))
        return said

    @staticmethod
    def _words(packet: Packet) -> dict[tuple[str, str], str]:
        texts = packet.texts()
        return {
            (key, place): there
            for source in packet.document["sources"]
            for place in source["locators"]
            if (there := place_text(texts[key := f"{source['source_id']}@{source['version']}"],
                                    place)) is not None
        }  # fmt: skip


def in_series(packet: Packet, project: str | None = None) -> Packet:
    """The same packet for a Meeting of a series, so that it can be enrolled."""
    path = packet.folder / "PACKET.json"
    document = json.loads(path.read_text())
    document["occurrence"]["series_id"] = "series-fern"
    if project is not None:
        document["occurrence"]["project_id"] = project
        document["scopes"][0]["subject_id"] = project
    path.write_text(json.dumps(document))
    return Packet.load(packet.folder)


def identity() -> LayoutIdentity:
    return layout_identity(required_notebook_fonts())


__all__ = ["EXCLUSIONS", "FOLDER", "ResearchSide", "Service", "Told", "WatchedWriter", "enroll",
           "identity", "in_series", "owned", "service_settings"]  # fmt: skip
