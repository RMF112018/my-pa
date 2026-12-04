"""PREPLOOP WP1: the operator transcript backfill end to end on PostgreSQL.

Marked `database` (a disposable current-head clone). The command is run
through `my_pa.bootstrap.meeting_transcript_backfill.main`, exactly as the
operator runs it, with settings from the environment: a files workspace over a
temporary directory, the transcript source pointing at it, and Meetings
written under the local operator Principal (the one the command acts as).

Proved here: a dry run writes no row in any table (every table of the
metadata counted before and after) and writes only its report; `--apply`
attaches exactly the proposed folders through the capability (transcript rows,
audit rows) and never binds an ambiguous, unmatched or duplicate folder; a
second apply answers `no_op` for each and adds nothing; the target assertions
and the `--meetings-dir` check refuse before anything is read or written; an
unknown `state.json` schema fails closed. Every name, title and transcript is
synthetic.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.engine import make_url

from my_pa.bootstrap import meeting_transcript_backfill as backfill
from my_pa.bootstrap.gateway import local_principal
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.tables import (
    METADATA,
    audit_events,
    meeting_transcripts,
    meetings,
)

pytestmark = pytest.mark.database

PREFIX: Final = "My PA/Meetings"
AT: Final = datetime(2026, 12, 1, tzinfo=UTC)
BARE: Final = b"[00:00:01] Speaker 1: synthetic bare line\n[00:00:04] Speaker 2: reply\n"
HEADED: Final = b"# Synthetic\n\n### Transcript\n\n[00:01] Name: synthetic headed\n"
V1: Final = b"---\nformat: timestamped_md_v1\n---\n[00:00:01] Speaker 1: synthetic v1 line\n"


@dataclass
class Scene:
    engine: Engine
    root: Path
    meetings_dir: Path
    expect: list[str]
    reports: Path
    ids: dict[str, str]

    def run(self, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict[str, Any]]:
        code = backfill.main([*self.expect, *argv])
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1, lines
        return code, json.loads(lines[0])

    def report(self, name: str) -> dict[str, Any]:
        document = json.loads((self.reports / name).read_text(encoding="utf-8"))
        assert isinstance(document, dict)
        return document

    def counts(self) -> dict[str, int]:
        with self.engine.connect() as connection:
            return {
                table.fullname: int(
                    connection.execute(select(func.count()).select_from(table)).scalar_one()
                )
                for table in METADATA.tables.values()
            }

    def transcripts(self) -> list[tuple[str, str]]:
        with self.engine.connect() as connection:
            return [
                (str(row.meeting_id), str(row.path))
                for row in connection.execute(
                    select(meeting_transcripts.c.meeting_id, meeting_transcripts.c.path).order_by(
                        meeting_transcripts.c.path
                    )
                )
            ]

    def audits(self) -> int:
        with self.engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count())
                    .select_from(audit_events)
                    .where(audit_events.c.capability == "meetings.transcript.attach")
                ).scalar_one()
            )


def _meeting(engine: Engine, title: str, start: datetime) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=local_principal().principal_id,
                title=title,
                start_at=start,
                timezone_name="America/New_York",
                created_at=AT,
                updated_at=AT,
            )
        )
    return meeting_id


def _folder(root: Path, name: str, data: bytes, file_name: str = "transcript.md") -> None:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / file_name).write_bytes(data)


@pytest.fixture
def scene(
    disposable_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Scene]:
    engine = create_database_engine(disposable_database)
    root = tmp_path / "workspace"
    meetings_dir = root / PREFIX
    meetings_dir.mkdir(parents=True)
    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setenv("MY_PA_DATABASE_URL", disposable_database)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("MY_PA_FILES_WORKSPACE_ID", "mcp")
    monkeypatch.setenv("MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID", "mcp")
    monkeypatch.setenv("MY_PA_MEETING_TRANSCRIPTS_PREFIX", PREFIX)
    with engine.connect() as connection:
        head = str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one())
    database = str(make_url(disposable_database).database)
    ids = {
        "weekly": _meeting(engine, "Weekly OAC", datetime(2026, 12, 3, 14, tzinfo=UTC)),
        "review": _meeting(engine, "RFI Review", datetime(2026, 11, 19, 15, tzinfo=UTC)),
        "twin_a": _meeting(engine, "Standup", datetime(2026, 12, 2, 14, tzinfo=UTC)),
        "twin_b": _meeting(engine, "Standup", datetime(2026, 12, 2, 16, tzinfo=UTC)),
        "bound": _meeting(engine, "Calendar title", datetime(2026, 12, 1, 14, tzinfo=UTC)),
    }
    # The proposed: one by title, one by state.json, one whose duplicate collapses.
    _folder(meetings_dir, "20261203-12-03 Weekly OAC", V1)
    _folder(meetings_dir, "20261201-Plaud title", HEADED)
    _folder(meetings_dir, "20261119-RFI Review", BARE)
    # The lowercase twin (a name differing beyond case: macOS volumes fold case).
    _folder(meetings_dir, "20261119-rfi_review", BARE, "transcript.txt")
    # Never bound: two same-titled Meetings that day, and no Meeting at all.
    _folder(meetings_dir, "20261202-Standup", BARE + b"[00:00:09] Speaker 1: standup\n")
    _folder(meetings_dir, "20261204-Nobody", BARE + b"[00:00:09] Speaker 1: nobody\n")
    (meetings_dir / "_Plaud Sync").mkdir()
    state = {
        "schema_version": 1,
        "records": [
            {
                "status": "COMMITTED",
                "path": f"{PREFIX}/20261201-Plaud title/transcript.md",
                "meeting_id": ids["bound"],
                "recording_id": "f_synthetic",
                "source_version": 3,
            }
        ],
    }
    (meetings_dir / "_Plaud Sync" / "state.json").write_text(json.dumps(state), encoding="utf-8")
    try:
        yield Scene(
            engine,
            root,
            meetings_dir,
            ["--expected-database", database, "--expected-alembic-head", head],
            reports,
            ids,
        )
    finally:
        engine.dispose()


def _common(scene: Scene, report: str) -> list[str]:
    return [
        "--meetings-dir",
        str(scene.meetings_dir),
        "--plaud-state",
        str(scene.meetings_dir / "_Plaud Sync" / "state.json"),
        "--report",
        str(scene.reports / report),
    ]


def _statuses(document: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    return {f["path"]: (f["status"], f["meeting_id"]) for f in document["folders"]}


def test_a_dry_run_writes_no_row_and_reports_every_folder(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    before = scene.counts()
    code, out = scene.run(capsys, *_common(scene, "dry.json"))
    assert code == backfill.EXIT_OK, out
    assert scene.counts() == before
    document = scene.report("dry.json")
    assert document["mode"] == "dry_run"
    assert document["target"]["meetings_dir_matches_workspace"] is True
    assert _statuses(document) == {
        "20261119-RFI Review": ("proposed", scene.ids["review"]),
        "20261119-rfi_review": ("duplicate_of", None),
        "20261201-Plaud title": ("proposed", scene.ids["bound"]),
        "20261202-Standup": ("ambiguous", None),
        "20261203-12-03 Weekly OAC": ("proposed", scene.ids["weekly"]),
        "20261204-Nobody": ("unmatched", None),
    }
    by_path = {f["path"]: f for f in document["folders"]}
    assert by_path["20261201-Plaud title"]["binding_source"] == "plaud_state"
    assert by_path["20261201-Plaud title"]["recording"]["source_recording_id"] == "f_synthetic"
    assert {c["meeting_id"] for c in by_path["20261202-Standup"]["candidates"]} == {
        scene.ids["twin_a"],
        scene.ids["twin_b"],
    }
    assert by_path["20261119-rfi_review"]["duplicate_of"] == "20261119-RFI Review"
    assert document["ignored_entries"] == ["_Plaud Sync"]
    assert document["state"]["committed_with_meeting"] == 1
    rendered = (scene.reports / "dry.json").read_text(encoding="utf-8")
    for utterance in ("synthetic bare line", "synthetic headed", "synthetic v1 line"):
        assert utterance not in rendered
    assert out["by_status"]["proposed"] == 3


def test_apply_attaches_the_proposed_only_and_a_second_apply_is_all_no_op(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = scene.run(capsys, *_common(scene, "apply.json"), "--apply")
    assert code == backfill.EXIT_OK, out
    document = scene.report("apply.json")
    statuses = _statuses(document)
    assert statuses["20261119-RFI Review"][0] == "applied"
    assert statuses["20261201-Plaud title"][0] == "applied"
    assert statuses["20261203-12-03 Weekly OAC"][0] == "applied"
    assert statuses["20261202-Standup"] == ("ambiguous", None)
    assert statuses["20261204-Nobody"] == ("unmatched", None)
    assert statuses["20261119-rfi_review"] == ("duplicate_of", None)
    assert scene.transcripts() == [
        (scene.ids["review"], f"{PREFIX}/20261119-RFI Review/transcript.md"),
        (scene.ids["bound"], f"{PREFIX}/20261201-Plaud title/transcript.md"),
        (scene.ids["weekly"], f"{PREFIX}/20261203-12-03 Weekly OAC/transcript.md"),
    ]
    assert scene.audits() == 3
    applied = {f["path"]: f["result"] for f in document["folders"] if f["status"] == "applied"}
    assert all(r["transcript_id"].startswith("mtr_") for r in applied.values())

    before = scene.counts()
    code, out = scene.run(capsys, *_common(scene, "again.json"), "--apply")
    assert code == backfill.EXIT_OK, out
    again = _statuses(scene.report("again.json"))
    assert sorted(status for status, _ in again.values()) == [
        "ambiguous",
        "duplicate_of",
        "no_op",
        "no_op",
        "no_op",
        "unmatched",
    ]
    after = scene.counts()
    # A no_op attach writes its audit row and nothing else.
    changed = {name for name in before if before[name] != after[name]}
    assert changed <= {audit_events.fullname}
    assert len(scene.transcripts()) == 3


def test_a_changed_file_after_planning_is_an_attach_error_not_a_bind(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = backfill.cli_attacher

    def tampering(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        attach = original(*args, **kwargs)

        def wrapped(payload: Any) -> Any:  # noqa: ANN401
            target = scene.meetings_dir / str(payload["workspace_path"])
            target.write_bytes(target.read_bytes() + b"[00:09:59] Speaker 9: changed\n")
            return attach(payload)

        return wrapped

    monkeypatch.setattr(backfill, "cli_attacher", tampering)
    code, _out = scene.run(capsys, *_common(scene, "tampered.json"), "--apply")
    assert code == backfill.EXIT_APPLY_ERRORS
    statuses = _statuses(scene.report("tampered.json"))
    assert statuses["20261203-12-03 Weekly OAC"][0] == "error:conflict"
    assert scene.transcripts() == []


@pytest.mark.parametrize(
    ("change", "refused"),
    [
        ("head", "target_mismatch"),
        ("database", "target_mismatch"),
        ("meetings_dir", "meetings_dir_mismatch"),
        ("state", "state_invalid"),
        ("report_exists", "report_exists"),
        ("report_dir_missing", "report_dir_unwritable"),
        ("report_dir_readonly", "report_dir_unwritable"),
    ],
)
def test_refusals_write_nothing(
    scene: Scene, capsys: pytest.CaptureFixture[str], change: str, refused: str
) -> None:
    argv = [*_common(scene, "refused.json"), "--apply"]
    if change == "head":
        scene.expect[-1] = "0000deadbeef"
    elif change == "database":
        scene.expect[1] = "some_other_database"
    elif change == "meetings_dir":
        copy = scene.root.parent / "copy"
        copy.mkdir()
        argv[1] = str(copy)
    elif change == "state":
        state = scene.reports / "state.json"
        state.write_text(json.dumps({"schema_version": 2, "records": []}), encoding="utf-8")
        argv[3] = str(state)
    elif change == "report_dir_missing":
        argv[5] = str(scene.reports / "absent" / "refused.json")
    elif change == "report_dir_readonly":
        readonly = scene.reports / "readonly"
        readonly.mkdir(mode=0o500)
        argv[5] = str(readonly / "refused.json")
    else:
        (scene.reports / "refused.json").write_text("{}", encoding="utf-8")
    before = scene.counts()
    code, out = scene.run(capsys, *argv)
    assert (code, out["refused"]) == (backfill.EXIT_REFUSED, refused)
    assert scene.counts() == before
    if change != "report_exists":
        assert not (scene.reports / "refused.json").exists()
    assert not (scene.reports / "absent").exists()
    if change == "report_dir_readonly":
        assert list((scene.reports / "readonly").iterdir()) == []
        (scene.reports / "readonly").chmod(0o700)


def test_a_lookalike_meetings_dir_reaches_the_device_inode_check_and_refuses(
    scene: Scene, capsys: pytest.CaptureFixture[str]
) -> None:
    """`<tmp>/elsewhere/My PA/Meetings` passes the suffix test, so only the
    device/inode comparison with the store's root can tell it apart."""
    lookalike = scene.root.parent / "elsewhere" / PREFIX
    lookalike.mkdir(parents=True)
    _folder(lookalike, "20261203-12-03 Weekly OAC", V1)
    argv = _common(scene, "dry.json")
    argv[1] = str(lookalike)
    before = scene.counts()
    code, out = scene.run(capsys, *argv)
    assert code == backfill.EXIT_OK, out
    # The dry run reports the comparison rather than refusing on it.
    assert scene.report("dry.json")["target"]["meetings_dir_matches_workspace"] is False
    argv = [*_common(scene, "refused.json"), "--apply"]
    argv[1] = str(lookalike)
    code, out = scene.run(capsys, *argv)
    assert (code, out["refused"]) == (backfill.EXIT_REFUSED, "meetings_dir_mismatch")
    assert scene.counts() == before
    assert not (scene.reports / "refused.json").exists()
    assert scene.transcripts() == []


def test_a_store_that_cannot_be_composed_refuses_transcripts_unavailable(
    scene: Scene, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace root overlapping the managed document root cannot be composed:
    even a dry run refuses `transcripts_unavailable` and writes nothing."""
    monkeypatch.setenv("MY_PA_MANAGED_DOCUMENT_ROOT", str(scene.root / "My PA"))
    before = scene.counts()
    code, out = scene.run(capsys, *_common(scene, "refused.json"))
    assert (code, out["refused"]) == (backfill.EXIT_REFUSED, "transcripts_unavailable")
    # Only the code leaves: no host path in the message.
    assert str(scene.root) not in json.dumps(out)
    assert scene.counts() == before
    assert not (scene.reports / "refused.json").exists()
