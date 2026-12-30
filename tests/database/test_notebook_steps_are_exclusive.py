"""MPI-DDEP I04: the older notebook step and the immutable editions, over one database.

At most one of them ever sends for a Meeting: whichever comes first, by the scheduled step
or by the direct command, and also at the same moment.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import Connection, text

from my_pa.application.meeting_notebook_editions import EditionSettings, MeetingNotebookEditions
from my_pa.contracts.ports import (
    NotebookDeliveryError,
    NotebookDeliveryKind,
    NotebookDeliveryStatus,
)
from my_pa.domain.meeting.notebook_edition import Edition, EditionState
from my_pa.infrastructure.persistence.meeting_notebook_editions import SqlEditionStore
from my_pa.infrastructure.persistence.meeting_notebooks import SqlMeetingNotebookRepository
from tests.database import test_meeting_notebooks as meeting_notebooks
from tests.database.test_meeting_notebooks import NOW, World, _record, world
from tests.unit.test_meeting_notebook_editions import Clock, Nas, Pdf, Provider

pytestmark = pytest.mark.database
__all__ = ["world"]  # the fixture

MINUTE = timedelta(minutes=1)
WAITING = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"


def editions(world: World, provider: Provider) -> MeetingNotebookEditions:
    return MeetingNotebookEditions(
        store=SqlEditionStore(world.engine, world.mine),
        nas=Nas(),
        pdf=Pdf(),
        provider=provider,
        settings=EditionSettings(folder="/Synthetic/Notebooks"),
        clock=provider.clock,
    )


def older_rows(world: World) -> list[tuple[str, ...]]:
    with world.engine.connect() as connection:
        rows = connection.execute(
            text("SELECT t::text FROM knowledge.meeting_notebook_deliveries t ORDER BY 1")
        )
        return [tuple(row) for row in rows]


@pytest.mark.parametrize("confirmed", [True, False])
def test_after_an_edition_was_sent_the_older_step_and_command_leave_the_meeting_alone(
    world: World, confirmed: bool
) -> None:
    meeting = world.meeting()
    provider = Provider(Clock(NOW))
    if not confirmed:
        provider.create_error = NotebookDeliveryError("timeout")
    editions(world, provider).run()
    (row,) = SqlEditionStore(world.engine, world.mine).editions([meeting])
    assert row.state is (EditionState.CONFIRMED if confirmed else EditionState.UNCERTAIN)
    before = older_rows(world)
    service = world.service()
    assert dict(service.run_due(world.mine).counts) == {"edition_owned": 1}
    assert service.deliver_now(world.mine, meeting).code == "edition_owned"
    assert service.deliver_now(world.mine, meeting, recheck=True).code == "edition_owned"
    assert (world.uploader.puts, older_rows(world)) == ([], before)
    assert not (world.root / "My PA").exists()


def test_an_edition_that_was_only_planned_does_not_stop_the_older_step(world: World) -> None:
    meeting = world.meeting()
    editions(world, Provider(Clock(NOW), admitted=False)).run()
    (row,) = SqlEditionStore(world.engine, world.mine).editions([meeting])
    assert not row.state.possibly_sent
    assert dict(world.service().run_due(world.mine).counts) == {"delivered": 1}
    # From here on the older notebook is the primary.
    provider = Provider(Clock(NOW))
    editions(world, provider).run()
    assert provider.calls == []


def test_another_principals_edition_stops_nobody(world: World) -> None:
    theirs = world.meeting(world.theirs)
    world.meeting()
    provider = Provider(Clock(NOW))
    MeetingNotebookEditions(
        store=SqlEditionStore(world.engine, world.theirs), nas=Nas(), pdf=Pdf(),
        provider=provider, settings=EditionSettings(folder="/Synthetic/Notebooks"),
        clock=provider.clock,
    ).run()  # fmt: skip
    assert len(provider.calls) == 1
    with world.ledger()() as unit:
        assert not unit.meeting_notebooks.claimed_by_an_edition(world.mine, theirs)
        assert unit.meeting_notebooks.claimed_by_an_edition(world.theirs, theirs)
    assert dict(world.service().run_due(world.mine).counts) == {"delivered": 1}


@pytest.mark.parametrize(
    ("status", "reason", "kind"),
    [
        (NotebookDeliveryStatus.DELIVERED, None, NotebookDeliveryKind.REGULAR),
        (NotebookDeliveryStatus.DELIVERED, None, NotebookDeliveryKind.STANDUP_COMBINED),
        (NotebookDeliveryStatus.UPLOADING, "uploading", NotebookDeliveryKind.REGULAR),
        (NotebookDeliveryStatus.FAILED, "timeout", NotebookDeliveryKind.REGULAR),
        (NotebookDeliveryStatus.FAILED, "timeout", NotebookDeliveryKind.STANDUP_PREP_ONLY),
    ],
)
def test_an_older_notebook_delivered_or_uncertain_is_the_primary_for_good(
    world: World, status: NotebookDeliveryStatus, reason: str | None, kind: NotebookDeliveryKind
) -> None:
    meeting = world.meeting()
    delivered = status is NotebookDeliveryStatus.DELIVERED
    with world.ledger()() as unit:
        unit.meeting_notebooks.save_delivery(
            world.mine,
            _record(meeting, status=status, reason_code=reason, kind=kind,
                    delivered_at=NOW if delivered else None),
        )  # fmt: skip
    before = older_rows(world)
    provider = Provider(Clock(NOW))
    editions(world, provider).run()
    assert provider.calls == [] and older_rows(world) == before


def test_an_edition_sent_while_the_older_step_was_about_to_upload_stops_it(world: World) -> None:
    """Between its look and its `uploading` row: nothing is sent, and no row is written."""
    meeting = world.meeting()
    provider = Provider(Clock(NOW))
    real = world.uploader.stat

    def between(path: str) -> object:
        editions(world, provider).run()
        world.uploader.stat = real  # type: ignore[method-assign]
        return real(path)

    world.uploader.stat = between  # type: ignore[assignment,method-assign]
    assert dict(world.service().run_due(world.mine).counts) == {"edition_owned": 1}
    assert (len(provider.calls), world.uploader.puts, older_rows(world)) == (1, [], [])
    assert world.service().deliver_now(world.mine, meeting).code == "edition_owned"


def test_both_steps_at_the_same_moment_send_one_notebook_per_meeting(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither has the shared step lock here, which is the worst case; twelve Meetings."""
    ids = [world.meeting(start=NOW + (20 + n) * MINUTE) for n in range(12)]
    provider = Provider(Clock(NOW))
    gate = threading.Barrier(3)
    # The real renderer is not made for threads; the steps are processes of their own.
    monkeypatch.setattr(meeting_notebooks, "notebook_pdf", Pdf)

    def new() -> None:
        gate.wait(timeout=20)
        editions(world, provider).run()

    def old() -> None:
        gate.wait(timeout=20)
        world.service().run_due(world.mine)

    def direct() -> None:
        service = world.service()
        gate.wait(timeout=20)
        for meeting in reversed(ids):
            service.deliver_now(world.mine, meeting)

    with ThreadPoolExecutor(3) as pool:
        for each in [pool.submit(new), pool.submit(old), pool.submit(direct)]:
            each.result()
    with world.engine.connect() as connection:
        ours = set(connection.execute(
            text("SELECT meeting_id FROM knowledge.meeting_notebook_editions"
                 " WHERE state IN ('sending', 'uncertain', 'confirmed')")).scalars())  # fmt: skip
        theirs = set(connection.execute(
            text("SELECT meeting_id FROM knowledge.meeting_notebook_deliveries"
                 " WHERE status IN ('delivered', 'uploading')")).scalars())  # fmt: skip
        waiting = connection.scalar(
            text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND database ="
                 " (SELECT oid FROM pg_database WHERE datname = current_database())")
        )  # fmt: skip
    assert not ours & theirs and ours | theirs == set(ids)
    assert len(provider.calls) == len(ours) and waiting == 0


@pytest.mark.parametrize("first", ["older", "edition"])
def test_a_step_that_has_looked_but_not_stored_yet_makes_the_other_one_wait(
    world: World, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """The two write different tables, so without the lock per Meeting both would send."""
    world.meeting()
    provider = Provider(Clock(NOW))
    monkeypatch.setattr(meeting_notebooks, "notebook_pdf", Pdf)
    steps = {
        "older": lambda: dict(world.service().run_due(world.mine).counts),
        "edition": lambda: dict(editions(world, provider).run().outcomes),
    }
    other = steps["edition" if first == "older" else "older"]
    began: list[Future[dict[str, int]]] = []

    def the_other_one_begins() -> None:
        """In the open transaction of the first: until the other waits for it, or is done."""
        began.append(pool.submit(other))
        until = time.monotonic() + 20
        while time.monotonic() < until and not began[0].done():
            with world.engine.connect() as connection:
                if connection.scalar(text(WAITING)):
                    return
            time.sleep(0.01)

    asked, stored = SqlMeetingNotebookRepository.claimed_by_an_edition, SqlEditionStore._store
    looks = []

    def look(self: SqlMeetingNotebookRepository, principal_id: str, meeting_id: str) -> bool:
        answer = asked(self, principal_id, meeting_id)
        looks.append(answer)
        if first == "older" and len(looks) == 2:  # the one that is stored with `uploading`
            the_other_one_begins()
        return answer

    def store(self: SqlEditionStore, connection: Connection, edition: Edition, was: int) -> bool:
        answer = stored(self, connection, edition, was)
        if first == "edition" and edition.state is EditionState.SENDING and not began:
            the_other_one_begins()
        return answer

    monkeypatch.setattr(SqlMeetingNotebookRepository, "claimed_by_an_edition", look)
    monkeypatch.setattr(SqlEditionStore, "_store", store)
    with ThreadPoolExecutor(1) as pool:
        steps[first]()
        said = began[0].result(timeout=30)
    assert (len(world.uploader.puts), len(provider.calls)) == (
        (1, 0) if first == "older" else (0, 1)
    )
    assert "confirmed" not in said and "delivered" not in said
