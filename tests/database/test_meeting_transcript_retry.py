"""FFX: the transcript publication retry and chunked appends end to end on PostgreSQL.

Marked `database` (a disposable current-head clone). The retry is composed by
`bootstrap.meeting_transcript_retry.transcript_retry_sweep` from settings in the
environment, exactly as the cycles plane composes it: a files workspace over a
temporary directory, the transcript source pointing at it, and Meetings under
the local operator Principal. The chunked file is built through
`ApplicationService.invoke` with `files.write_text` and `append_to_version`, so
its preimages are real `file_workspace_versions` rows.

Proved here: a legacy complete file is attached through the capability (a
transcript row and an audit row); a marker-first chunked build stalled after
its first chunk is `marker_mismatch` and attached only once its last append
makes the file equal the marker; a chunked build without a marker is
`awaiting_marker` (its appends left files history), and so, by default, is a
complete marker-less single-shot file; a same-titled pair is
`ambiguous` and a folder whose only same-titled Meeting belongs to another
Principal is `unmatched` -- neither is bound; a restarted step finds both
attached digests `already_attached` and writes no row. Every name, title and
transcript is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Engine, func, insert, select

from my_pa.application.commands import WriteFileText
from my_pa.application.file_workspace import FileWorkspaceApplication
from my_pa.application.meeting_transcript_retry import COMPLETION_MARKER
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.meeting_transcript_retry import transcript_retry_sweep
from my_pa.bootstrap.settings import load_settings
from my_pa.contracts.v1.capabilities import EffectiveLimits
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import permitted_purposes
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.tables import audit_events, meeting_transcripts, meetings
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork

pytestmark = pytest.mark.database

PREFIX: Final = "My PA/Meetings"
ZONE: Final = ZoneInfo("America/New_York")
LEGACY: Final = b"[00:00:01] Speaker 1: synthetic legacy line\n[00:00:04] Speaker 2: reply\n"
CHUNKS: Final = (
    "[00:00:01] Speaker 1: synthetic chunk one é\n",
    "[00:00:05] Speaker 2: synthetic chunk two 🎙\n",
    "[00:00:09] Speaker 1: synthetic chunk three\n",
)
LIMITS: Final = EffectiveLimits(
    max_page_size=200, default_page_size=50, max_fetch_bytes=8 * 1024 * 1024, max_enrollment_depth=0
)


@dataclass
class Scene:
    engine: Engine
    meetings_dir: Path
    folder_day: str
    files: ApplicationService

    def write(self, path: str, text: str, key: str, **extra: str) -> dict[str, Any]:
        command = WriteFileText(
            workspace_id="mcp", path=path, text=text, idempotency_key=key, **extra
        )
        principal = local_principal()
        (purpose,) = permitted_purposes(command.capability)
        envelope = self.files.invoke(
            RequestMetadata(
                request_id=issue_identifier(IdKind.CORRELATION),
                capability=command.capability,
                purpose=purpose,
                principal_id=principal.principal_id,
                requested_at=datetime.now(UTC),
            ),
            command,
            principal=principal,
            transport=CaptureTransport.LOCAL,
        )
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result

    def transcripts(self) -> list[tuple[str, str, str]]:
        with self.engine.connect() as connection:
            return sorted(
                (str(row.meeting_id), str(row.path), str(row.sha256))
                for row in connection.execute(
                    select(
                        meeting_transcripts.c.meeting_id,
                        meeting_transcripts.c.path,
                        meeting_transcripts.c.sha256,
                    )
                )
            )

    def attach_audits(self) -> int:
        with self.engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count())
                    .select_from(audit_events)
                    .where(audit_events.c.capability == "meetings.transcript.attach")
                ).scalar_one()
            )


def _meeting(engine: Engine, title: str, start: datetime, principal_id: str | None = None) -> str:
    meeting_id = issue_identifier(IdKind.MEETING)
    with engine.begin() as connection:
        connection.execute(
            insert(meetings).values(
                meeting_id=meeting_id,
                principal_id=principal_id or local_principal().principal_id,
                title=title,
                start_at=start,
                timezone_name="America/New_York",
                created_at=start,
                updated_at=start,
            )
        )
    return meeting_id


def _put(folder: Path, data: bytes, *, age: timedelta, marker: bool = True) -> None:
    """A single-shot publication; by default with its completion marker (written first)."""
    folder.mkdir(parents=True, exist_ok=True)
    if marker:
        document = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
        (folder / COMPLETION_MARKER).write_text(json.dumps(document), encoding="utf-8")
    path = folder / "transcript.md"
    path.write_bytes(data)
    moment = (datetime.now(UTC) - age).timestamp()
    os.utime(path, (moment, moment))


@pytest.fixture
def scene(
    disposable_database: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Scene]:
    engine = create_database_engine(disposable_database)
    root = tmp_path / "workspace"
    meetings_dir = root / PREFIX
    meetings_dir.mkdir(parents=True)
    monkeypatch.setenv("MY_PA_DATABASE_URL", disposable_database)
    monkeypatch.setenv("MY_PA_FILES_WORKSPACE_ROOT", str(root))
    monkeypatch.setenv("MY_PA_FILES_WORKSPACE_ID", "mcp")
    monkeypatch.setenv("MY_PA_FILES_DISK_RESERVE_BYTES", "0")
    monkeypatch.setenv("MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID", "mcp")
    monkeypatch.setenv("MY_PA_MEETING_TRANSCRIPTS_PREFIX", PREFIX)
    monkeypatch.setenv("MY_PA_TRANSCRIPT_RETRY_ENABLED", "true")
    day = datetime.now(UTC).astimezone(ZONE).date() - timedelta(days=1)
    start = datetime(day.year, day.month, day.day, 10, tzinfo=ZONE).astimezone(UTC)
    _meeting(engine, "Synthetic Legacy", start)
    _meeting(engine, "Synthetic Chunked", start + timedelta(hours=1))
    _meeting(engine, "Synthetic Twin", start + timedelta(hours=2))
    _meeting(engine, "Synthetic Twin", start + timedelta(hours=3))
    # Another Principal's Meeting with a matching title: never a candidate.
    _meeting(engine, "Synthetic Foreign", start, principal_id="prn_ffxforeign000001")
    audit = SqlAlchemyAuditSink(engine)
    files = ApplicationService(
        unit_of_work=lambda: SqlAlchemyUnitOfWork(engine, audit=audit),
        limits=LIMITS,
        file_workspace=FileWorkspaceApplication(
            FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0),
            workspace_id="mcp",
            max_upload_bytes=8_000_000,
        ),
    )
    try:
        yield Scene(engine, meetings_dir, day.strftime("%Y%m%d"), files)
    finally:
        engine.dispose()


def test_complete_files_are_attached_and_partial_or_ambiguous_ones_never(
    scene: Scene,
) -> None:
    day = scene.folder_day
    _put(scene.meetings_dir / f"{day}-Synthetic Legacy", LEGACY, age=timedelta(hours=2))
    _put(
        scene.meetings_dir / f"{day}-Synthetic Twin",
        LEGACY + b"[00:00:09] S: t\n",
        age=timedelta(hours=2),
    )
    _put(
        scene.meetings_dir / f"{day}-Synthetic Foreign",
        LEGACY + b"[00:00:09] S: f\n",
        age=timedelta(hours=2),
    )
    # Marker-less, complete and long quiet: waits for its marker by default.
    _put(
        scene.meetings_dir / f"{day}-Synthetic Bare",
        LEGACY + b"[00:00:09] S: b\n",
        age=timedelta(days=1),
        marker=False,
    )
    whole = "".join(CHUNKS).encode()
    marker = {"sha256": hashlib.sha256(whole).hexdigest(), "bytes": len(whole)}
    # The marker-first build: the marker, then a create, then appends.
    folder = f"{PREFIX}/{day}-Synthetic Chunked"
    chunked = f"{folder}/transcript.md"
    (scene.meetings_dir / f"{day}-Synthetic Chunked").mkdir()
    scene.write(f"{folder}/{COMPLETION_MARKER}", json.dumps(marker), "ffx-m")
    version = scene.write(chunked, CHUNKS[0], "ffx-c0")["entry"]["version"]
    # A build that skipped the marker: its appends leave files history.
    unmarked = f"{PREFIX}/{day}-Synthetic Unmarked/transcript.md"
    (scene.meetings_dir / f"{day}-Synthetic Unmarked").mkdir()
    other = scene.write(unmarked, CHUNKS[0], "ffx-u0")["entry"]["version"]
    scene.write(unmarked, CHUNKS[1], "ffx-u1", append_to_version=other)

    sweep = transcript_retry_sweep(load_settings(), scene.engine)
    first = dict(sweep.run().counts)
    assert first["applied"] == 1, first
    assert first["marker_mismatch"] == 1  # stalled after chunk 0: never attached
    assert first["awaiting_marker"] == 2  # the unmarked build and the bare file
    assert first["ambiguous"] == 1 and first["unmatched"] == 1
    assert [path for _m, path, _s in scene.transcripts()] == [
        f"{PREFIX}/{day}-Synthetic Legacy/transcript.md"
    ]
    assert scene.attach_audits() == 1
    rendered = json.dumps(first)
    assert "Synthetic" not in rendered and day not in rendered

    for index, chunk in enumerate(CHUNKS[1:], start=1):
        version = scene.write(chunked, chunk, f"ffx-c{index}", append_to_version=version)["entry"][
            "version"
        ]
    assert (scene.meetings_dir / f"{day}-Synthetic Chunked" / "transcript.md").read_bytes() == whole
    second = dict(sweep.run().counts)
    assert second["applied"] == 1 and second["settled"] == 1, second
    assert second["incomplete_unchanged"] == 2
    attached = {path: sha for _m, path, sha in scene.transcripts()}
    assert attached[chunked] == hashlib.sha256(whole).hexdigest()
    assert unmarked not in attached
    assert scene.attach_audits() == 2

    restarted = transcript_retry_sweep(load_settings(), scene.engine)
    third = dict(restarted.run().counts)
    assert third["already_attached"] == 2 and third["ambiguous"] == 1, third
    assert third["awaiting_marker"] == 2
    assert scene.attach_audits() == 2
    assert len(scene.transcripts()) == 2
