"""WP-RMNT-2: the write steps' switches and composition, the rmapi write verbs and the typed pages.

Never the real cloud: the rmapi verbs run against the fake executable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from my_pa.application.meeting_notebook_writes import WriteReport
from my_pa.bootstrap import meeting_notebook_writes as composition
from my_pa.bootstrap.meeting_notebooks import MEETING_NOTEBOOKS_LOCK_KEY, NotebookCompositionError
from my_pa.bootstrap.settings import SettingsError, load_settings
from my_pa.contracts.ports import NotebookDeliveryError
from my_pa.domain.meeting.notebook_writes import (
    SUMMARY_MARKER,
    TRANSCRIPTION_MARKER,
    LayoutItem,
    transcription_footer,
)
from my_pa.infrastructure.meeting_notebooks.render import page_texts
from my_pa.infrastructure.meeting_notebooks.typed_pages import TypedPages
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.meeting_notebook_fixtures import required_notebook_fonts
from tests.unit.test_meeting_notebook_plane import _ALWAYS, _DB, _run, _Service

_ON = {
    **_DB,
    "MY_PA_NOTEBOOK_APPEND_ENABLED": "true",
    "MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED": "true",
    "MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "/run/secrets/rmapi.conf",
    "MY_PA_FILES_WORKSPACE_ROOT": "/srv/w/mcp",
}
DOC = "/TBR/TBR Meetings/20261207-0900-Synthetic [Zoom]"


def test_defaults_are_off_hourly_and_two_minute_budget() -> None:
    settings = load_settings(_DB)
    assert settings.notebook_append_enabled is False
    assert settings.notebook_summary_insert_enabled is False
    assert settings.notebook_writes_interval_seconds == 3600
    assert settings.notebook_writes_run_budget_s == 120
    assert settings.notebook_summary_archive_folder == "/TBR/Archive/_pre-summary originals"
    assert settings.notebook_summary_quiet_minutes == 60
    configured = composition.notebook_write_settings(load_settings(_ON))
    assert configured.run_budget.total_seconds() == 120
    # One upload's per-call timeout is kept in reserve before an insert moves anything.
    assert configured.insert_reserve.total_seconds() == settings.meeting_notebooks_rmapi_timeout_s
    assert configured.quiet_period.total_seconds() == 3600


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": ""}, "RMAPI_CONFIG"),
        ({"MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG": "rmapi.conf"}, "RMAPI_CONFIG"),
        ({"MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER": "TBR/Archive"}, "ARCHIVE_FOLDER"),
        ({"MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER": "/TBR/../x"}, "ARCHIVE_FOLDER"),
        ({"MY_PA_NOTEBOOK_WRITES_INTERVAL_SECONDS": "60"}, "interval"),
        ({"MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S": "601"}, "budget"),
        ({"MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S": "45"}, "RMAPI_TIMEOUT_S"),
        ({"MY_PA_NOTEBOOK_SUMMARY_QUIET_MINUTES": "1441"}, "quiet"),
    ],
)
def test_bad_settings_refuse_at_startup(override: dict[str, str], message: str) -> None:
    with pytest.raises((SettingsError, ValueError)) as raised:
        load_settings({**_ON, **override})
    assert message.casefold() in str(raised.value).casefold()


class _Writer:
    def __init__(self, *, error: bool = False) -> None:
        self.error = error
        self.calls: list[str] = []

    def append_due(self, principal_id: str) -> WriteReport:
        self.calls.append("append")
        if self.error:
            raise RuntimeError("synthetic: never printed")
        return WriteReport(due=1, counts={"appended": 1})

    def summary_due(self, principal_id: str) -> WriteReport:
        self.calls.append("summary")
        return WriteReport(due=1, counts={"inserted": 1})


def _run_writes(
    monkeypatch: pytest.MonkeyPatch, writer: _Writer | Exception, env: dict[str, str] = _ON
) -> tuple[int, list[str]]:
    from apps import worker as worker_app

    def compose(*_args: object, **_kwargs: object) -> _Writer:
        if isinstance(writer, Exception):
            raise writer
        return writer

    monkeypatch.setattr(worker_app, "notebook_writer", compose)
    return _run(monkeypatch, env, _Service())


def test_each_switch_composes_its_own_step_under_the_notebook_lock(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from apps import worker as worker_app

    writer = _Writer()
    code, seen = _run_writes(monkeypatch, writer)
    assert (code, seen) == (0, [*_ALWAYS, "notebook_summary", "notebook_append"])
    assert sorted(writer.calls) == ["append", "summary"]
    step = worker_app.notebook_write_step(writer.append_due, "notebook_append", "prn_x", 3600)
    assert step.lock_key == MEETING_NOTEBOOKS_LOCK_KEY
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line[:1] == "{"]
    assert {"event": "notebook_append.run", "due": 1, "counts": {"appended": 1}} in lines
    only_append = {**_ON, "MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED": "false"}
    _code, seen = _run_writes(monkeypatch, _Writer(), only_append)
    assert seen == [*_ALWAYS, "notebook_append"]


def test_a_raising_write_is_one_closed_line_and_missing_fonts_disable_the_steps(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _run_writes(monkeypatch, _Writer(error=True))
    assert code == 0
    out = capsys.readouterr().out
    assert '"run_failed": 1' in out and "synthetic" not in out
    code, seen = _run_writes(monkeypatch, NotebookCompositionError("fonts_missing"))
    assert (code, seen) == (0, [*_ALWAYS])
    assert '"notebook_writes.disabled"' in capsys.readouterr().out


def test_the_cli_refuses_a_database_it_was_not_told_about(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(composition, "load_settings", lambda: load_settings(_ON))
    code = composition.main(["append", "nbrd_00000000synthetic01", "--expected-database", "y"])
    assert code == 1
    assert json.loads(capsys.readouterr().out) == {"refused": "target_mismatch"}


# ---- the rmapi write verbs -------------------------------------------------------------


def test_the_write_verbs_never_force_and_escape_the_mv_glob(tmp_path: Path) -> None:
    fake = FakeRmapi(tmp_path, folders=("/TBR", "/TBR/TBR Meetings", "/TBR/Archive"))
    delivery = fake.delivery()
    name = DOC.rpartition("/")[2]
    delivery.put_document("/TBR/TBR Meetings", name, _rmdoc_bytes())
    delivery.ensure_folder("/TBR/Archive/held")
    delivery.move(DOC, "/TBR/Archive/held")
    verbs = [call["args"] for call in fake.calls() if call["args"][0] in ("put", "mv")]
    assert verbs[0][0] == "put" and verbs[0][1].endswith(f"/{name}.rmdoc")
    assert verbs[0][2] == "/TBR/TBR Meetings"
    assert verbs[1] == ["mv", DOC.replace("[", "\\[").replace("]", "\\]"), "/TBR/Archive/held"]
    assert f"/TBR/Archive/held/{name}" in fake.load()["entries"]
    with pytest.raises(NotebookDeliveryError):
        delivery.move("/TBR/TBR Meetings/a*b", "/TBR/Archive/held")
    # The name is taken now: an upload without `--force` is refused, never replaces.
    delivery.put_document("/TBR/Archive/held", "other", _rmdoc_bytes())
    with pytest.raises(NotebookDeliveryError):
        delivery.put_document("/TBR/Archive/held", "other", _rmdoc_bytes())
    assert not any("--force" in args for args in verbs)


def test_content_only_names_the_pdf_after_the_document(tmp_path: Path) -> None:
    fake = FakeRmapi(tmp_path)
    fake.document("/TBR/TBR Meetings/n")
    fake.archive("/TBR/TBR Meetings/n", _rmdoc_bytes())
    fake.delivery().put_content_only("/TBR/TBR Meetings", "n", _pdf(5))
    (call,) = [call["args"] for call in fake.calls() if call["args"][0] == "put"]
    assert call[:2] == ["put", "--content-only"] and call[2].endswith("/n.pdf")
    assert call[3] == "/TBR/TBR Meetings"


def _pdf(pages: int) -> bytes:
    from tests.notebook_reads_fixtures import typed_pdf

    return typed_pdf(pages)


def _rmdoc_bytes() -> bytes:
    from tests.notebook_reads_fixtures import rmdoc

    return rmdoc()


# ---- the typed pages -------------------------------------------------------------------


def test_typed_pages_embed_dejavu_and_carry_their_markers() -> None:
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    pages = TypedPages(required_notebook_fonts())
    items = tuple(LayoutItem("bullet", f"Synthetic item {n} " + "word " * 30) for n in range(40))
    summary = pages.summary_pdf(
        items, size=(509.345, 679.127), topic="Synthetic", date_label="d", time_label="t"
    )
    typed = pages.transcription_pdf(
        items,
        size=(509.345, 679.127),
        topic="Synthetic",
        date_label="d",
        time_label="t",
        footer=transcription_footer("synthetic-client", 2),
        first_page=7,
    )
    for pdf, marker in ((summary, SUMMARY_MARKER), (typed, TRANSCRIPTION_MARKER)):
        assert pages.page_count(pdf) > 1
        assert all(marker in text for text in pages.page_texts(pdf))
        document = pdfium.PdfDocument(pdf)
        try:
            for index in range(len(document)):
                for text in page_texts(document[index]):
                    assert text.embedded
                    assert text.font_name.split("+", 1)[-1] in ("DejaVuSans", "DejaVuSans-Bold")
                    assert text.left >= 23.5 and text.right <= 509.345 - 23.5
        finally:
            document.close()
    assert f"7 / {6 + pages.page_count(typed)}" in pages.page_texts(typed)[0]
    assert pages.page_count(pages.compose([(summary, 0, 1), (typed, 1, 2)])) == 2
