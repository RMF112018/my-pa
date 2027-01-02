"""MPI-DDEP 07: the whole native service, each part under a database login of its own.

The worker's process runs as `simulated-worker`, which can read the records of the research roles
and write none. The controller, the owner and the reader store theirs under their own logins.
Everything goes through the steps of `apps.worker`; no test calls the hand-over.

People, projects and authority are invented. One thing is changed on the throwaway database: the
moment that the store of the records sets comes from the invented clock (`research_store_clock`),
as everything else here does. Who wrote a record comes from the login all the same.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from sqlalchemy import Engine, create_engine, make_url, text

from my_pa.application.joint_research import Evidence, Plan
from my_pa.application.joint_research_bridge import parent_attempt
from my_pa.application.prep_handover import Research
from my_pa.application.prep_service import REQUEST
from my_pa.application.research_codec import evidence_bytes, read_earlier, return_bytes
from my_pa.bootstrap.prep_notebooks import PrepPorts, stored_research
from my_pa.domain.meeting.prep_dispatch import Phase, PrepJob
from my_pa.domain.meeting.prep_run import WorkerRun, WorkerStage
from my_pa.infrastructure.database.prep_roles import role_statements
from my_pa.infrastructure.persistence.prep_service import (
    SqlResearchBook,
    SqlResearchReturns,
    SqlWorkerRuns,
    store_record,
)
from tests.database.communications_search_world import World
from tests.db.fictional_clock import fictional_engine
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import CONTROLLER, OWNER, READER, simulated_authority
from tests.ddep_joint.documents import Reader, texts_of
from tests.ddep_joint.packets import MINUTE, Packet
from tests.ddep_joint.receipts import simulated
from tests.ddep_joint.returns import Records, records
from tests.ddep_joint.service import Service

WORKER: Final = "simulated-worker"
LOGINS: Final = {OWNER: "owner", CONTROLLER: "controller", READER: "reader", WORKER: "worker"}
#: A public synthetic fixture for a throwaway cluster.
_PASSWORD: Final = "synthetic-role-fixture-0000000000000000"  # noqa: S105
_OWN: Final = "knowledge.research_records, knowledge.research_role_members"


def provision(url: str) -> dict[str, str]:
    """What an operator does, with the statements that the product has for it. The URL of each."""
    engine = create_engine(url)
    with engine.begin() as link:
        link.execute(text("SELECT pg_advisory_xact_lock(7070707)"))
        for name in LOGINS:
            # Logins are of the cluster, and other tests may be making them in this moment.
            if not link.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": name}):
                link.exec_driver_sql(
                    f"DO $$ BEGIN CREATE ROLE \"{name}\" LOGIN NOSUPERUSER PASSWORD '{_PASSWORD}';"
                    " EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$"
                )
        for statement in role_statements(PRINCIPAL, {part: name for name, part in LOGINS.items()}):
            link.exec_driver_sql(statement)
        # The cleaning step, which the product runs under the plane's own login, runs as this one.
        link.exec_driver_sql(
            "GRANT DELETE ON knowledge.prep_research_returns, knowledge.prep_research_earlier"
            f' TO "{WORKER}"'
        )
        link.exec_driver_sql(
            "GRANT EXECUTE ON FUNCTION knowledge.forget_research_records(text, timestamptz)"
            f' TO "{WORKER}"'
        )
    engine.dispose()
    base = make_url(url)
    return {
        name: base.set(username=name, password=_PASSWORD).render_as_string(hide_password=False)
        for name in LOGINS
    }


class NativeService(Service):
    """Two processes of the product, and the four parts around them."""

    def __init__(self, url: str, root: Path, first: Packet) -> None:
        self.logins = provision(url)
        self.engines: dict[str, Engine] = {
            name: fictional_engine(one) for name, one in self.logins.items()
        }
        super().__init__(url, root, first, register=True)
        # The owner's own address is learned from a mail that the owner sent, as in the product.
        self.letters = World(self.comp.engine, PRINCIPAL)
        self.letters.message(
            999_999, subject="Synthetic", text=None, when=self.comp.clock.now - timedelta(days=60),
            participants=(("from", "owner@example.com"),), lanes=(("sent", "verified"),),
            body_state="withheld",
        )  # fmt: skip

    def new_process(self) -> None:
        with self.comp.engine.begin() as link:  # the invented clock, for every login
            link.exec_driver_sql("GRANT USAGE ON SCHEMA fictional TO PUBLIC")
            link.exec_driver_sql("GRANT SELECT ON fictional.clock TO PUBLIC")
        from apps import worker

        from my_pa.bootstrap.prep_notebooks import compose_prep_notebooks

        mine, ports = self.engines[WORKER], self.ports()
        settings = self.settings.model_copy(update={"database_url": self.logins[WORKER]})
        self.parts = compose_prep_notebooks(
            settings, mine, PRINCIPAL, ports=ports, log=self.lines.append
        )
        self.steps = worker.prep_notebook_steps(settings, mine, PRINCIPAL, ports)
        comp = self.comp
        comp.dispatch, comp.ledger = self.parts.dispatch, self.parts.ledger
        comp.store = self.parts.store  # type: ignore[assignment]
        comp.tick = lambda: self.plane("prep_dispatch")  # type: ignore[method-assign]
        comp.notebooks = lambda: self.plane(  # type: ignore[method-assign]
            "notebook_editions", "notebook_notices"
        )

    def ports(self) -> PrepPorts:
        comp, mine = self.comp, self.engines[WORKER]
        return PrepPorts(
            clock=comp.clock, monotonic=comp.monotonic, token=comp.token, provider=comp.cloud,
            sink=self.sink,
            research=stored_research(mine, PRINCIPAL),
        )  # fmt: skip

    # ---- what the four parts do ----------------------------------------------------------

    def store(
        self, login: str, kind: str, name: str, body: bytes, request_id: str | None = None,
        at: Any = None,  # noqa: ANN401
    ) -> None:  # fmt: skip
        """Under this login, at the moment of the invented clock (or `at`)."""
        moment = self.comp.clock.now if at is None else at
        with self.comp.engine.begin() as link:
            link.exec_driver_sql(
                "CREATE OR REPLACE FUNCTION knowledge.research_store_clock() RETURNS timestamptz"
                f" LANGUAGE sql VOLATILE AS $$ SELECT '{moment.isoformat()}'::timestamptz $$"
            )
        with self.engines[login].begin() as link:
            store_record(link, PRINCIPAL, kind, name, body, request_id)

    @property
    def runs(self) -> SqlWorkerRuns:
        return SqlWorkerRuns(self.comp.engine, PRINCIPAL)

    def run_at(self, stage: WorkerStage) -> WorkerRun | None:
        for one in self.parts.workers:
            run = self.runs.open_run(one.name)
            if run is not None and run.stage is stage:
                return run
        return None

    def until(self, stage: WorkerStage, latest: Any = None) -> WorkerRun:  # noqa: ANN401
        """Turn the plane, minute by minute, until a worker has come to this stage."""
        latest = latest or self.first.entry().start_at
        while self.comp.clock.now < latest:
            self.plane()
            if (run := self.run_at(stage)) is not None:
                return run
            self.comp.clock.now += MINUTE
        raise RuntimeError(f"no worker came to {stage.value}")

    def request_of(self, packet: Packet, run: WorkerRun) -> dict[str, Any]:
        request = copy.deepcopy(self.request(packet))
        request["binding"]["roster_receipt"]["sha256"] = run.roster_sha256
        return request

    def ask(self, packet: Packet, run: WorkerRun, **change: Any) -> dict[str, Any]:  # noqa: ANN401
        """The controller says what is to be researched for this attempt."""
        request = self.request_of(packet, run)
        body = {
            "schema": REQUEST, "attempt": run.attempt, "request": request,
            "descriptors": [[*key, said] for key, said in packet.descriptors.items()], **change,
        }  # fmt: skip
        self.store(
            CONTROLLER, "request", f"{run.job_id}/{run.attempt}",
            json.dumps(body, sort_keys=True).encode(), request["request_id"],
        )  # fmt: skip
        return request

    def research(
        self, packet: Packet, request: Mapping[str, Any], given: Mapping[str, Any],
        document: bytes | None, judge: Callable[[Reader], object] = id,
        judge_whole: Callable[[Reader, Mapping[str, object] | None], object] | None = None,
        spoil: Callable[[dict[str, Any]], object] = id,
    ) -> tuple[Records, Evidence]:  # fmt: skip
        """The researcher works and hands in; the owner, controller and reader store theirs."""
        run = self.run_at(WorkerStage.RESEARCHING)
        assert run is not None and run.job_id is not None and run.attempt is not None
        job = self.comp.ledger.get(run.job_id)
        assert job is not None
        plan = Plan.freeze(request)
        made = records(given, packet, plan, parent_attempt(job))
        assert made.shape == ()
        name = plan.request["request_id"]
        while self.comp.clock.now < made.finished:
            self.comp.clock.now = min(made.finished, self.comp.clock.now + MINUTE)
            self.plane("prep_worker")
        self.side.packet = packet
        evidence = self.side.read_sources(plan.request, packet.cutoff)
        reads, stores = simulated_authority(made, evidence, simulated(made, evidence), spoil)
        for (policy, revision), one in stores.policies.items():
            self.store(CONTROLLER, "policy", f"{policy}@{revision}", one.body, None, one.written_at)
        for reference, one in stores.approvals.items():
            self.store(OWNER, "approval", reference, one.body, None, one.written_at)
        for one in stores.given:
            self.store(CONTROLLER, "authorization", "added", one.body, name, one.written_at)
        for one in stores.read:
            self.store(READER, "capture", one.sha256, one.body, name, one.written_at)
        self.store(READER, "evidence", "found", evidence_bytes(evidence), name)
        reader = Reader(made.plan, evidence, self._words(packet))
        reader.read(made.reports, texts_of(made.plan, document))
        judge(reader)
        for one in reader.kept:
            self.store(READER, "judgement", one.sha256, one.body, name, one.written_at)
        self.hand_in(run, Research(made.plan, made.reports, made.synthesis, reads, document, None,
                                   made.set_aside or {}))  # fmt: skip
        # The reader's own process makes the finished brief, and judges it before it says "done".
        (mine,) = [one for one in self.parts.workers if one.name == run.worker]
        finished, before = mine.to_read(), len(reader.kept)
        subject = None if finished is None else finished.subject
        if judge_whole is not None:
            judge_whole(reader, subject)
        elif subject is not None:
            reader.judge_whole(subject, self.comp.clock.now)
        for one in reader.kept[before:]:
            self.store(READER, "judgement", one.sha256, one.body, name, one.written_at)
        self.finish(run, name)
        return made, evidence

    def hand_in(self, run: WorkerRun, research: Research) -> None:
        assert run.job_id is not None and run.attempt is not None
        handed_in = SqlResearchReturns(self.engines[WORKER], PRINCIPAL)
        assert handed_in.hand_in(run.job_id, run.attempt, return_bytes(research))

    def finish(self, run: WorkerRun, request_id: str) -> None:
        """The reader says that it is done, with exactly what was handed in."""
        assert run.job_id is not None and run.attempt is not None
        given = SqlResearchReturns(self.engines[READER], PRINCIPAL)
        with self.comp.engine.begin() as link:
            link.exec_driver_sql(f'GRANT SELECT ON knowledge.prep_research_returns TO "{READER}"')
        found = given.returned(run.job_id, run.attempt)
        assert found is not None
        self.store(READER, "finished", found[0], b"{}", request_id)

    def job(self, phase: Phase) -> PrepJob:
        rows = self.comp.ledger.latest_revision(self.first.meeting_id)
        return next(row for row in rows if row.phase is phase)

    def through(
        self, packet: Packet, given_for: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        document: bytes | None, **more: Any,  # noqa: ANN401
    ) -> WorkerRun:  # fmt: skip
        """One phase, from the calendar to the last notebook step, by the plane's own turns."""
        run = self.until(WorkerStage.WANTING_REQUEST)
        self.comp.clock.now = max(self.comp.clock.now, packet.cutoff)
        request = self.ask(packet, run)
        self.plane("prep_worker")
        made, evidence = self.research(packet, request, given_for(request), document, **more)
        self.plane("prep_worker")
        last = packet.entry().start_at - (100 if packet.phase is Phase.INITIAL else 30) * MINUTE
        while self.comp.clock.now < last:
            self.plane()
            self.comp.clock.now += 5 * MINUTE
        if packet.phase is Phase.INITIAL:
            kept = SqlResearchBook(self.comp.engine, PRINCIPAL).earlier(packet.meeting_id)
            body = None if kept is None else read_earlier(kept).submitted
            handover = self.parts.handover
            assert handover is not None
            self._remember(packet, made, evidence, body, handover.run_id(self.job(packet.phase)))
        return next(one for one in self.runs.of_job(run.job_id or "") if one.run_id == run.run_id)
