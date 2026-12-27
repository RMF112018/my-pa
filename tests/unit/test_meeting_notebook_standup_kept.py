"""A standup's notebook, once delivered or possibly delivered, is never replaced.

Owner decision 2026-12-27, on the existing delivery step. Every Meeting and prep here is
invented; the cloud is a fake.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

import my_pa.application.meeting_notebook_delivery as delivery_module
from my_pa.bootstrap.meeting_notebooks import notebook_settings
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.ports import (
    NotebookDeliveryStatus,
    NotebookMeetingInput,
    RemoteDocument,
)
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.unit.test_meeting_notebook_delivery import NOW, PRINCIPAL, SERIES, World, _meeting

STANDUP = "mtg_Standup00001"
CITED = "## Decisions\n- Pour on 12/07/26 [cmsg_a1b2c3d4 | email_Crane_Alice_12/03/26]\n"
MINUTE = timedelta(minutes=1)
PATH = "/TBR/TBR Meetings/20261204-0945-Synthetic meeting"


@pytest.fixture
def world(tmp_path: Path) -> World:
    root = tmp_path / "workspace"
    root.mkdir()
    return World(root, keep_series_id=SERIES)


def _standup(world: World, meeting_id: str = STANDUP) -> NotebookMeetingInput:
    return world.add(_meeting(meeting_id, series=SERIES, prep=CITED))


def _files(world: World) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in (world.root / "My PA").rglob("*.pdf")}


Change = Callable[[NotebookMeetingInput], NotebookMeetingInput]
CHANGES: dict[str, Change] = {
    "prep": lambda m: replace(m, prep_version_number=2, prep_markdown=CITED + "- New item\n"),
    "citation": lambda m: replace(
        m, prep_version_number=2, prep_markdown=CITED.replace("12/03/26", "12/04/26")
    ),
    "same_version": lambda m: replace(m, prep_markdown=CITED + "- New item\n"),
    "title": lambda m: replace(m, title="Another title"),
    "start": lambda m: replace(m, start_at=m.start_at + 10 * MINUTE),
    "earlier": lambda m: replace(m, start_at=m.start_at - 10 * MINUTE),
    "no_prep": lambda m: replace(m, prep_version_number=0, prep_markdown=None),
    "only_me": lambda m: replace(m, title="Another title", attendee_emails=("rmf@example.com",)),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES)
@pytest.mark.parametrize("identity", ["known", "unknown"])
def test_a_delivered_standup_notebook_stays_as_it_is(
    world: World, change: Change, identity: str
) -> None:
    meeting = _standup(world)
    if identity == "unknown":
        world.uploader.during_put = lambda: setattr(world.uploader, "stat_error", "rmapi_error")
    assert world.run() == {"delivered": 1}
    world.uploader.stat_error = None
    rows, files, docs = dict(world.rows), _files(world), dict(world.uploader.docs)
    stats = len(world.uploader.stats)
    world.add(change(meeting))
    for _ in range(3):
        world.now += MINUTE
        assert world.run() == {"standup_kept": 1}
    assert world.service().deliver_now(PRINCIPAL, STANDUP).code == "standup_kept"
    assert (world.rows, _files(world), world.uploader.docs) == (rows, files, docs)
    assert (len(world.uploader.puts), len(world.uploader.stats)) == (1, stats)
    assert world.service().held(PRINCIPAL, STANDUP) == "standup_kept"
    world.add(meeting)
    assert world.run() == {"unchanged": 1}
    assert world.service().held(PRINCIPAL, STANDUP) is None


def test_a_new_layout_does_not_replace_it(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _standup(world)
    world.run()
    monkeypatch.setattr(delivery_module, "LAYOUT_VERSION", "another")
    assert (world.run(), len(world.uploader.puts)) == ({"standup_kept": 1}, 1)


def test_each_new_standup_gets_its_own_and_other_meetings_are_replaced_as_before(
    world: World,
) -> None:
    _standup(world)
    other = world.add(_meeting("mtg_Other000001", prep=CITED))
    world.add(replace(other, title="Ordinary"))
    assert world.run() == {"delivered": 2}
    assert world.uploader.creates == ["20261204-0945-Synthetic meeting"]
    world.add(replace(other, title="Ordinary", prep_version_number=2, prep_markdown="- x\n"))
    world.add(replace(_standup(world, "mtg_Standup00002"), start_at=NOW + 50 * MINUTE))
    assert world.run() == {"delivered": 2, "unchanged": 1}
    assert [name for _, name, _ in world.uploader.puts].count("20261204-0945-Ordinary") == 2


def test_switched_off_a_standup_is_replaced_as_before_and_on_again_it_is_kept(
    world: World,
) -> None:
    meeting = _standup(world)
    world.run()
    world.add(CHANGES["prep"](meeting))
    assert world.run() == {"standup_kept": 1}
    world.keep_series_id = ""  # the rollback needs no change to the ledger
    assert world.service().held(PRINCIPAL, STANDUP) is None
    assert world.run() == {"delivered": 1}
    world.keep_series_id = SERIES
    world.add(replace(CHANGES["prep"](meeting), title="Another title"))
    assert (world.run(), len(world.uploader.puts)) == ({"standup_kept": 1}, 2)


# ---- an upload in doubt ----------------------------------------------------------------------


def _in_doubt(world: World, how: str, *, landed: bool) -> NotebookMeetingInput:
    """An upload that a restart cut short, or that failed after it began."""
    meeting = _standup(world)

    def cut() -> None:
        if landed:
            world.uploader.docs[PATH] = RemoteDocument("doc-landed", 0, "2026-12-04T14:00:00Z")
        if how == "restart":
            raise KeyboardInterrupt

    world.uploader.during_put = cut
    world.uploader.error = "timeout"
    if how == "restart":
        with pytest.raises(KeyboardInterrupt):
            world.run()
        assert world.row(meeting).status is NotebookDeliveryStatus.UPLOADING
    else:
        assert world.run() == {"failed": 1}
        assert world.row(meeting).status is NotebookDeliveryStatus.FAILED
    assert world.row(meeting).remote_path == PATH
    assert world.service().held(PRINCIPAL, STANDUP) == "standup_unresolved"
    world.uploader.during_put = world.uploader.error = None
    return meeting


@pytest.mark.parametrize("how", ["restart", "failed"])
@pytest.mark.parametrize("change", [None, "prep", "title", "start"])
def test_an_upload_in_doubt_that_landed_is_kept(world: World, how: str, change: str | None) -> None:
    meeting = _in_doubt(world, how, landed=True)
    if change is not None:
        world.add(CHANGES[change](meeting))
    rows, stats = dict(world.rows), len(world.uploader.stats)
    assert world.run() in ({"uploading": 1}, {"backoff": 1})
    assert len(world.uploader.stats) == stats
    world.now += 11 * MINUTE
    service = world.service()
    for _ in range(3):
        assert dict(service.run_due(PRINCIPAL).counts) == {"standup_kept": 1}
    assert world.uploader.stats[stats:] == [PATH]  # asked once, for the path that it went to
    assert (world.rows, world.uploader.puts) == (rows, [])
    assert world.uploader.docs[PATH].document_id == "doc-landed"


@pytest.mark.parametrize("how", ["restart", "failed"])
def test_an_upload_that_the_cloud_says_is_not_there_is_the_first_delivery(
    world: World, how: str
) -> None:
    meeting = _in_doubt(world, how, landed=False)
    world.add(CHANGES["title"](meeting))
    world.now += 11 * MINUTE
    assert world.run() == {"delivered": 1}
    assert list(world.uploader.docs) == ["/TBR/TBR Meetings/20261204-0945-Another title"]
    assert world.run() == {"unchanged": 1}


@pytest.mark.parametrize("code", ["rmapi_error", "timeout"])
def test_without_a_clear_answer_nothing_is_sent(world: World, code: str) -> None:
    _in_doubt(world, "failed", landed=False)
    rows = dict(world.rows)
    world.now += 11 * MINUTE
    world.uploader.stat_error = code
    assert world.run() == {"standup_unresolved": 1}
    assert (world.rows, world.uploader.puts) == (rows, [])
    assert "meeting_notebooks.standup_unresolved" in [line["event"] for line in world.logs]
    world.uploader.stat_error = None
    assert world.run() == {"delivered": 1}


def test_a_failure_before_the_upload_began_is_retried_as_before(world: World) -> None:
    meeting = _standup(world)
    world.uploader.stat_error = "rate_limited"
    assert world.run() == {"failed": 1}
    assert (world.row(meeting).remote_path, world.service().held(PRINCIPAL, STANDUP)) == (
        None,
        None,
    )
    world.uploader.stat_error = None
    world.add(CHANGES["title"](meeting))
    assert world.run() == {"delivered": 1}


def test_a_document_that_has_the_name_already_is_never_replaced(world: World) -> None:
    _standup(world)
    other = RemoteDocument("doc-other", 0, "2026-12-04T13:00:00Z")
    world.uploader.docs[PATH] = other
    assert world.run() == {"skipped_modified_remote": 1}
    # One that appears between the look and the upload: the cloud refuses, and it is kept.
    second = World(world.root, keep_series_id=SERIES)
    _standup(second)
    inner = second.uploader.put_new

    def late(folder: str, name: str, pdf: bytes) -> str:
        second.uploader.docs[PATH] = other
        return inner(folder, name, pdf)

    second.uploader.put_new = late  # type: ignore[method-assign]
    assert second.run() == {"failed": 1}
    second.now += 2 * MINUTE
    assert second.run() == {"standup_kept": 1}
    assert (second.uploader.docs, second.uploader.puts) == ({PATH: other}, [])


def test_a_recheck_only_sends_again_what_the_cloud_no_longer_has(world: World) -> None:
    meeting = _standup(world)
    world.run()
    world.add(CHANGES["title"](meeting))
    service = world.service()
    assert service.deliver_now(PRINCIPAL, STANDUP, recheck=True).code == "standup_kept"
    world.uploader.docs.clear()
    assert world.run() == {"standup_kept": 1}  # never by itself
    assert world.service().deliver_now(PRINCIPAL, STANDUP, recheck=True).code == "delivered"
    assert len(world.uploader.puts) == 2


def test_no_log_line_names_the_meeting(world: World) -> None:
    meeting = _standup(world)
    world.run()
    world.add(CHANGES["title"](meeting))
    world.run()
    assert world.logs[-1] == {"event": "meeting_notebooks.standup_kept", "meeting_id": STANDUP}


# ---- the uploader and the settings -----------------------------------------------------------


def test_create_never_uses_force_and_a_taken_name_is_refused(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir()
    fake = FakeRmapi(tmp_path / "home")
    cloud = fake.delivery()
    assert cloud.put_new("/TBR/TBR Meetings", "one", b"%PDF-1") == "/TBR/TBR Meetings/one"
    puts = [call["args"] for call in fake.calls() if call["args"][0] == "put"]
    assert len(puts) == 1
    assert "--force" not in puts[0]


def test_the_switch_is_on_and_needs_the_series() -> None:
    def series(**values: object) -> str:
        url = "postgresql+psycopg://nobody@localhost/none"
        settings = Settings(database_url=url, **values)  # type: ignore[arg-type]
        return notebook_settings(settings).keep_series_id

    assert series() == ""
    assert series(meeting_notebooks_standup_series_id=SERIES) == SERIES
    assert (
        series(meeting_notebooks_standup_series_id=SERIES, meeting_notebooks_keep_standup=False)
        == ""
    )
