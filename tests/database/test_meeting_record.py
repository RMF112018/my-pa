"""PREPLOOP WP1: the Meeting record on a real database (AC1.1-AC1.5).

Marked `database` (a disposable current-head clone). Every call goes through
`normalize` and `ApplicationService.invoke` -- the path every transport takes --
on the production SQL unit of work, with a real files workspace store over a
temporary directory, so path containment, symbolic-link refusal, the byte
read, the content identity, the version flip, the record-ready pair and the
audit rows are all the production code's. Every transcript, note, title and
identifier here is synthetic.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from my_pa.adapters.normalization import normalize
from my_pa.adapters.remote_request import compose_remote_arguments
from my_pa.application.errors import ApplicationError, InvalidRequestError
from my_pa.application.file_workspace import FileWorkspaceApplication
from my_pa.application.service import ApplicationService
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository
from my_pa.infrastructure.persistence.tables import (
    audit_events,
    meeting_record_ready_pairs,
    meeting_transcripts,
    record_events,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.conftest import DEFAULT_LIMITS
from tests.contract.test_meeting_mcp import _insert_partition
from tests.contract.test_transport_parity import document

pytestmark = pytest.mark.database

NOW: Final = datetime(2026, 12, 4, 15, tzinfo=UTC)
WORKSPACE: Final = "mcp"
PREFIX: Final = "My PA/Meetings"
ATTACH: Final = "meetings.transcript.attach"
RECORD: Final = "meetings.record.read"
CONTEXT: Final = "meetings.context.read"
CLIENT: Final = "synthetic-remote-client"

V1_ONE = (
    b"---\nformat: timestamped_md_v1\n---\n"
    b"[00:00:01] Speaker A: synthetic opening line\n"
    b"[00:00:09] Speaker B: synthetic reply\n"
)
V1_TWO = (
    b"---\nformat: timestamped_md_v1\n---\n"
    b"[00:00:01] Speaker A: synthetic opening line, corrected\n"
    b"[00:01:30] Speaker B: synthetic closing\n"
)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class World:
    engine: Engine
    audit_engine: Engine
    root: Path
    mine: str
    theirs: str
    workspace_id: str | None = WORKSPACE

    def service(self, *, workspace_id: str | None = WORKSPACE) -> ApplicationService:
        audit = SqlAlchemyAuditSink(self.audit_engine)
        store = FilesystemFileWorkspaceStore(self.root, disk_reserve_bytes=0)
        return ApplicationService(
            unit_of_work=lambda: SqlAlchemyUnitOfWork(self.engine, audit=audit),
            limits=DEFAULT_LIMITS,
            clock=lambda: NOW,
            communications_enabled=True,
            file_workspace=FileWorkspaceApplication(store=store, workspace_id=WORKSPACE),
            meeting_transcripts_workspace_id=workspace_id,
            meeting_transcripts_prefix=PREFIX,
        )

    def call(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        principal_id: str | None = None,
        service: ApplicationService | None = None,
        remote: bool = False,
    ) -> ResponseEnvelope:
        principal_id = principal_id or self.mine
        principal = Principal(principal_id, PrincipalKind.OPERATOR, authenticated=True)
        capability = Capability(name)
        metadata, command = normalize(name, document(capability, principal_id, payload))
        if not remote:
            return (service or self.service()).invoke(metadata, command, principal=principal)
        purpose = sorted(permitted_purposes(capability))[0]
        return (service or self.service()).invoke(
            metadata,
            command,
            principal=principal,
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=frozenset({(capability, purpose)}),
            authenticated_client_id=CLIENT,
        )

    def ok(self, name: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        envelope = self.call(name, payload, **kwargs)
        assert envelope.error is None, envelope.error
        result = envelope.to_canonical_dict()["result"]
        assert isinstance(result, dict)
        return result

    def refused(self, name: str, payload: dict[str, Any], **kwargs: Any) -> tuple[str, list[str]]:  # noqa: ANN401
        """The refusal, whether normalization (before authorization) or the handler made it."""
        try:
            envelope = self.call(name, payload, **kwargs)
        except ApplicationError as error:
            return error.code.value, [detail.value for detail in error.safe_details]
        assert envelope.error is not None, name
        error_document = envelope.to_canonical_dict()["error"]
        assert isinstance(error_document, dict)
        return str(error_document["code"]), list(error_document.get("safe_details") or [])

    # ---- fixtures -------------------------------------------------------------------

    def meeting(self, *, notes: str | None = None, principal_id: str | None = None) -> str:
        payload: dict[str, Any] = {
            "title": "Synthetic sync",
            "start_at": "2026-12-03T15:00:00Z",
            "timezone_name": "UTC",
            "idempotency_key": issue_identifier(IdKind.CORRELATION),
        }
        if notes is not None:
            payload["notes_markdown"] = notes
        created = self.ok("meetings.create", payload, principal_id=principal_id)
        return str(created["meeting"]["meeting_id"])

    def write_notes(self, meeting_id: str, body: str, *, key: str | None = None) -> dict[str, Any]:
        version = self.ok("meetings.read", {"meeting_id": meeting_id})["meeting"]["version"]
        return self.ok(
            "meetings.update",
            {
                "meeting_id": meeting_id,
                "expected_version": version,
                "idempotency_key": key or issue_identifier(IdKind.CORRELATION),
                "notes_mode": "replace",
                "notes_markdown": body,
            },
        )

    def put(self, relative: str, data: bytes) -> str:
        target = self.root / PREFIX / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return relative

    def attach_payload(
        self, meeting_id: str, relative: str, data: bytes, **overrides: object
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "meeting_id": meeting_id,
            "workspace_path": relative,
            "sha256": _digest(data),
            "size_bytes": len(data),
            "format": "timestamped_md_v1",
            "recording": {
                "source": "plaud",
                "source_recording_id": "synthetic-rec-1",
                "source_version": 1,
                "started_at": "2026-12-03T15:00:00Z",
                "duration_ms": 90_000,
                "language": "en-US",
            },
        }
        payload.update(overrides)
        return payload

    def attach(self, meeting_id: str, relative: str, data: bytes, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return self.ok(ATTACH, self.attach_payload(meeting_id, relative, data), **kwargs)

    # ---- reads of the stored state -------------------------------------------------

    def transcripts(self, meeting_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(meeting_transcripts)
                    .where(meeting_transcripts.c.meeting_id == meeting_id)
                    .order_by(meeting_transcripts.c.version_number)
                ).mappings()
            ]

    def record_events(self, meeting_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(record_events)
                    .where(
                        record_events.c.record_family == "meeting_record",
                        record_events.c.record_id == meeting_id,
                    )
                    .order_by(record_events.c.sequence_number)
                ).mappings()
            ]

    def pairs(self, meeting_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    select(meeting_record_ready_pairs)
                    .where(meeting_record_ready_pairs.c.meeting_id == meeting_id)
                    .order_by(meeting_record_ready_pairs.c.ready_number)
                ).mappings()
            ]

    def audits(self, capability: str) -> int:
        with self.audit_engine.connect() as connection:
            return int(
                connection.execute(
                    select(func.count())
                    .select_from(audit_events)
                    .where(audit_events.c.capability == capability)
                ).scalar_one()
            )


@pytest.fixture
def world(disposable_database: str, tmp_path: Path) -> Iterator[World]:
    engine = create_database_engine(disposable_database)
    audit_engine = create_database_engine(disposable_database)
    root = tmp_path / "workspace"
    (root / PREFIX).mkdir(parents=True)
    try:
        with engine.begin() as connection:
            mine = _insert_partition(connection).principal.principal_id
            theirs = _insert_partition(connection).principal.principal_id
        yield World(engine, audit_engine, root, mine, theirs)
    finally:
        engine.dispose()
        audit_engine.dispose()


# ------------------------------------------------------------------ attach


def test_attach_stores_a_verified_version_and_answers_its_receipt(world: World) -> None:
    meeting = world.meeting()
    path = world.put("20261203-Synthetic/transcript.md", V1_ONE)
    receipt = world.attach(meeting, path, V1_ONE)

    assert receipt["outcome"] == "applied"
    assert receipt["record_state"] == "transcript_only"
    transcript = receipt["transcript"]
    assert transcript["transcript_id"].startswith("mtr_")
    assert transcript["version_number"] == 1
    assert transcript["is_current"] is True
    assert transcript["workspace_id"] == WORKSPACE
    assert transcript["workspace_path"] == path
    assert transcript["sha256"] == _digest(V1_ONE)
    assert transcript["size_bytes"] == len(V1_ONE)
    assert transcript["format"] == "timestamped_md_v1"
    assert transcript["utterance_count"] == 2
    assert transcript["last_offset_seconds"] == 9
    assert transcript["recording"]["source"] == "plaud"
    assert transcript["recording"]["started_at"] == "2026-12-03T15:00:00.000Z"
    assert "text" not in transcript

    (row,) = world.transcripts(meeting)
    assert row["content_text"] == V1_ONE.decode()
    assert row["path"] == f"{PREFIX}/{path}"
    assert row["principal_id"] == world.mine
    # A local caller's writer is its Principal, derived by the server.
    assert row["attached_by"] == client_ref_of(
        derive_creator(CreatorKind.LOCAL_PRINCIPAL, world.mine)
    )
    # No notes head: no record-ready pair yet.
    assert world.pairs(meeting) == []


def test_a_remote_attach_records_the_authenticated_client(world: World) -> None:
    meeting = world.meeting()
    path = world.put("remote/transcript.md", V1_ONE)
    world.attach(meeting, path, V1_ONE, remote=True)
    (row,) = world.transcripts(meeting)
    assert row["attached_by"] == client_ref_of(derive_creator(CreatorKind.REMOTE_CLIENT, CLIENT))


def test_the_same_bytes_again_are_a_no_op_with_the_same_receipt(world: World) -> None:
    meeting = world.meeting(notes="Synthetic notes")
    path = world.put("same/transcript.md", V1_ONE)
    first = world.attach(meeting, path, V1_ONE)
    again = world.attach(meeting, path, V1_ONE)
    assert again["outcome"] == "no_op"
    assert again["transcript"] == first["transcript"]
    assert len(world.transcripts(meeting)) == 1
    assert len(world.record_events(meeting)) == 1


def test_new_bytes_are_a_new_current_version_and_old_bytes_do_not_re_promote(
    world: World,
) -> None:
    meeting = world.meeting()
    one = world.put("v/one.md", V1_ONE)
    two = world.put("v/two.md", V1_TWO)
    world.attach(meeting, one, V1_ONE)
    second = world.attach(meeting, two, V1_TWO)
    assert second["outcome"] == "applied"
    assert second["transcript"]["version_number"] == 2
    first_row, second_row = world.transcripts(meeting)
    assert (first_row["is_current"], second_row["is_current"]) == (False, True)

    back = world.attach(meeting, one, V1_ONE)
    assert back["outcome"] == "no_op"
    assert back["transcript"]["version_number"] == 1
    assert back["transcript"]["is_current"] is False
    assert [row["is_current"] for row in world.transcripts(meeting)] == [False, True]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"sha256": "f" * 64}, ("conflict", ["hash_mismatch"])),
        ({"size_bytes": len(V1_ONE) + 1}, ("conflict", ["hash_mismatch"])),
        ({"format": "legacy_bare"}, ("invalid_request", ["transcript_format"])),
        ({"meeting_id": "mtg_" + "Z" * 16}, ("not_found", ["meeting_id"])),
        ({"workspace_path": "absent/transcript.md"}, ("not_found", ["workspace_path"])),
        ({"workspace_path": "../outside.md"}, ("invalid_request", ["path_outside_root"])),
        ({"workspace_path": "a/../../outside.md"}, ("invalid_request", ["path_outside_root"])),
        ({"workspace_path": "/etc/passwd"}, ("invalid_request", ["path_outside_root"])),
        ({"workspace_path": "a//b.md"}, ("invalid_request", ["workspace_path"])),
        ({"workspace_path": "folder"}, ("invalid_request", ["workspace_path"])),
        ({"idempotency_key": "caller-chosen"}, ("invalid_request", [])),
    ],
)
def test_attach_refusals_store_nothing_and_are_audited(
    world: World, overrides: dict[str, object], expected: tuple[str, list[str]]
) -> None:
    meeting = world.meeting(notes="Synthetic notes")
    path = world.put("refuse/transcript.md", V1_ONE)
    (world.root / PREFIX / "folder").mkdir()
    (world.root / "outside.md").write_bytes(V1_ONE)
    before = world.audits(ATTACH)
    payload = {**world.attach_payload(meeting, path, V1_ONE), **overrides}
    assert world.refused(ATTACH, payload) == expected
    assert world.transcripts(meeting) == []
    assert world.pairs(meeting) == []
    if overrides.keys() != {"idempotency_key"}:
        # Refused after authorization: the allowed audit row is the outcome's record.
        assert world.audits(ATTACH) == before + 1


def test_invalid_utf8_is_invalid_request(world: World) -> None:
    meeting = world.meeting()
    data = b"[00:00:01] A: \xff\xfe\n"
    path = world.put("bad/transcript.md", data)
    payload = world.attach_payload(meeting, path, data, format="legacy_bare")
    assert world.refused(ATTACH, payload) == ("invalid_request", ["encoding"])


def test_text_holding_nul_is_invalid_request_encoding_and_stores_nothing(world: World) -> None:
    meeting = world.meeting()
    data = b"[00:00:01] A: hello\x00world\n"
    path = world.put("nul/transcript.md", data)
    payload = world.attach_payload(meeting, path, data, format="legacy_bare")
    assert world.refused(ATTACH, payload) == ("invalid_request", ["encoding"])
    assert world.transcripts(meeting) == []


def test_a_foreign_meeting_is_not_found_and_stores_nothing(world: World) -> None:
    foreign = world.meeting(principal_id=world.theirs)
    path = world.put("foreign/transcript.md", V1_ONE)
    payload = world.attach_payload(foreign, path, V1_ONE)
    assert world.refused(ATTACH, payload) == ("not_found", ["meeting_id"])
    assert world.transcripts(foreign) == []


def test_a_symbolic_link_that_leaves_the_prefix_is_path_outside_root(world: World) -> None:
    meeting = world.meeting()
    outside = world.root / "outside.md"
    outside.write_bytes(V1_ONE)
    link_dir = world.root / PREFIX / "linked"
    link_dir.mkdir()
    (link_dir / "transcript.md").symlink_to(outside)
    elsewhere = world.root / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "transcript.md").write_bytes(V1_ONE)
    (world.root / PREFIX / "dirlink").symlink_to(elsewhere)
    before = world.audits(ATTACH)
    for relative in ("linked/transcript.md", "dirlink/transcript.md"):
        payload = world.attach_payload(meeting, relative, V1_ONE)
        assert world.refused(ATTACH, payload) == ("invalid_request", ["path_outside_root"])
    assert world.transcripts(meeting) == []
    assert world.pairs(meeting) == []
    # Refused after authorization: one allowed audit row per refused attach.
    assert world.audits(ATTACH) == before + 2


def test_the_attach_is_unavailable_without_a_transcript_folder_and_the_read_still_serves(
    world: World,
) -> None:
    off = world.service(workspace_id=None)
    meeting = world.meeting(notes="Synthetic notes")
    path = world.put("off/transcript.md", V1_ONE)
    payload = world.attach_payload(meeting, path, V1_ONE)
    assert world.refused(ATTACH, payload, service=off) == ("unavailable", [])
    unknown = world.service(workspace_id="not_composed")
    assert world.refused(ATTACH, payload, service=unknown) == ("unavailable", [])
    read = world.ok(RECORD, {"meeting_ids": [meeting]}, service=off)
    assert read["meetings"][0]["record_state"] == "notes_only"


def test_a_remote_caller_key_is_refused_before_anything_runs(world: World) -> None:
    meeting = world.meeting()
    path = world.put("key/transcript.md", V1_ONE)
    payload = world.attach_payload(meeting, path, V1_ONE, idempotency_key="caller-chosen")
    with pytest.raises(InvalidRequestError):
        compose_remote_arguments(
            capability_name=ATTACH,
            arguments={"payload": payload},
            principal=Principal(world.mine, PrincipalKind.OPERATOR, authenticated=True),
            grants=frozenset({(Capability.MEETINGS_TRANSCRIPT_ATTACH, Purpose.MEETING_AUTHORING)}),
            authenticated_client_id=CLIENT,
        )


# ------------------------------------------------------------------ the read


def test_record_read_answers_state_notes_transcript_pages_and_not_found(world: World) -> None:
    ready = world.meeting(notes="Synthetic notes body")
    notes_only = world.meeting(notes="Only notes")
    transcript_only = world.meeting()
    empty = world.meeting()
    foreign = world.meeting(principal_id=world.theirs, notes="Their notes")
    world.attach(ready, world.put("r/t.md", V1_ONE), V1_ONE)
    world.attach(transcript_only, world.put("t/t.md", V1_TWO), V1_TWO)
    unknown = "mtg_" + "Q" * 16

    answer = world.ok(
        RECORD,
        {
            "meeting_ids": [ready, unknown, notes_only, foreign, transcript_only, empty],
            "transcript_limit": 40,
        },
    )
    assert answer["not_found"] == [unknown, foreign]
    by_id = {entry["meeting_id"]: entry for entry in answer["meetings"]}
    assert [entry["meeting_id"] for entry in answer["meetings"]] == [
        ready,
        notes_only,
        transcript_only,
        empty,
    ]
    assert by_id[ready]["record_state"] == "ready"
    assert by_id[notes_only]["record_state"] == "notes_only"
    assert by_id[transcript_only]["record_state"] == "transcript_only"
    assert by_id[empty]["record_state"] == "empty"
    assert by_id[ready]["notes"]["text"] == "Synthetic notes body"
    assert by_id[empty]["notes"] is None and by_id[empty]["transcript"] is None

    page = by_id[ready]["transcript"]
    full = V1_ONE.decode()
    assert page["text"] == full[:40]
    assert page["offset"] == 0
    assert page["next_offset"] == 40
    assert page["character_count"] == len(full)
    assert page["version_number"] == 1
    assert page["workspace_path"] == "r/t.md"

    rest = world.ok(
        RECORD, {"meeting_ids": [ready], "transcript_offset": 40, "transcript_limit": 10_000}
    )["meetings"][0]["transcript"]
    assert rest["text"] == full[40:]
    assert rest["next_offset"] is None
    past = world.ok(RECORD, {"meeting_ids": [ready], "transcript_offset": 10_000})
    assert past["meetings"][0]["transcript"]["text"] == ""


def test_record_read_refuses_duplicates_and_more_than_ten(world: World) -> None:
    meeting = world.meeting()
    assert world.refused(RECORD, {"meeting_ids": [meeting, meeting]}) == (
        "invalid_request",
        ["meeting_ids_duplicate"],
    )
    many = ["mtg_" + f"{index:016d}" for index in range(11)]
    assert world.refused(RECORD, {"meeting_ids": many}) == (
        "invalid_request",
        ["meeting_ids_count"],
    )


# ------------------------------------------------------------------ AC1.4


def test_meetings_context_read_is_byte_identical_with_a_transcript_attached(
    world: World,
) -> None:
    meeting = world.meeting(notes="Synthetic notes for context")

    def context() -> str:
        result = world.ok(CONTEXT, {"meeting_ids": [meeting]})
        return json.dumps(result, sort_keys=True, separators=(",", ":"))

    before = context()
    world.attach(meeting, world.put("ctx/t.md", V1_ONE), V1_ONE)
    after = context()
    assert after == before
    assert "synthetic opening line" not in after
    assert "transcript" not in after


# ------------------------------------------------------------------ AC1.5


def test_the_record_ready_event_fires_once_per_pair_from_both_paths(world: World) -> None:
    meeting = world.meeting(notes="First notes")
    # Attach with notes present: the first pair, from the attach path.
    attached = world.attach(meeting, world.put("e/one.md", V1_ONE), V1_ONE)
    (first,) = world.record_events(meeting)
    assert first["event_kind"] == "created"
    assert first["record_version"] == 1
    assert first["changed_fields"] == ["notes", "transcript"]
    assert first["source_capability"] == ATTACH
    assert first["source_receipt_id"] == attached["transcript"]["transcript_id"]

    # Same bytes again: no new pair, no event.
    world.attach(meeting, world.put("e/one.md", V1_ONE), V1_ONE)
    assert len(world.record_events(meeting)) == 1

    # A notes write: a new pair, from the notes path, caused by the Meeting event.
    key = issue_identifier(IdKind.CORRELATION)
    written = world.write_notes(meeting, "Second notes", key=key)
    _, second = world.record_events(meeting)
    assert second["event_kind"] == "updated"
    assert second["record_version"] == 2
    assert second["changed_fields"] == ["notes"]
    assert second["source_capability"] == "meetings.update"
    assert second["source_receipt_id"] == written["history"]["history_id"]
    with world.engine.connect() as connection:
        cause = connection.execute(
            select(record_events.c.record_family, record_events.c.record_id).where(
                record_events.c.event_id == second["causation_event_id"]
            )
        ).one()
    assert tuple(cause) == ("meeting", meeting)

    # The notes write replayed with its key: no new pair, no event.
    world.ok(
        "meetings.update",
        {
            "meeting_id": meeting,
            "expected_version": written["meeting"]["version"] - 1,
            "idempotency_key": key,
            "notes_mode": "replace",
            "notes_markdown": "Second notes",
        },
    )
    assert len(world.record_events(meeting)) == 2

    # A new transcript version: a third pair, naming only the transcript.
    world.attach(meeting, world.put("e/two.md", V1_TWO), V1_TWO)
    third = world.record_events(meeting)[2]
    assert third["record_version"] == 3
    assert third["changed_fields"] == ["transcript"]

    pairs = world.pairs(meeting)
    assert [pair["ready_number"] for pair in pairs] == [1, 2, 3]
    assert [pair["event_id"] for pair in pairs] == [
        event["event_id"] for event in world.record_events(meeting)
    ]
    assert len({(pair["note_version_id"], pair["transcript_id"]) for pair in pairs}) == 3


def test_a_notes_write_without_a_transcript_fires_nothing(world: World) -> None:
    meeting = world.meeting(notes="First notes")
    world.write_notes(meeting, "Second notes")
    assert world.record_events(meeting) == []


def test_storage_refuses_a_second_event_for_one_pair(world: World) -> None:
    meeting = world.meeting(notes="Notes")
    world.attach(meeting, world.put("s/one.md", V1_ONE), V1_ONE)
    (pair,) = world.pairs(meeting)
    with world.engine.begin() as connection:
        repository = SqlMeetingRepository(connection)
        replayed = repository.insert_record_ready_pair(
            world.mine,
            meeting,
            ready_number=2,
            note_version_id=pair["note_version_id"],
            transcript_id=pair["transcript_id"],
            event_id=issue_identifier(IdKind.RECORD_EVENT),
            recorded_at=NOW,
        )
    assert replayed is False
    with (
        pytest.raises(IntegrityError, match="one_meeting_record_ready_event_per_pair"),
        world.engine.begin() as connection,
    ):
        connection.execute(
            insert(meeting_record_ready_pairs).values(
                {**pair, "ready_number": 2, "event_id": issue_identifier(IdKind.RECORD_EVENT)}
            )
        )
    assert len(world.pairs(meeting)) == 1


def test_concurrent_writers_of_one_pair_record_it_once(world: World) -> None:
    """Two transactions race for one unrecorded pair without the Meeting lock: storage decides.

    Notes N1 + transcript T1, then notes N2, then transcript T2 record the pairs
    (N1,T1), (N2,T1), (N2,T2); (N1,T2) is a real pair of this Meeting nothing has
    recorded, so both racers try to insert it under different ready numbers.
    """
    meeting = world.meeting(notes="First notes")
    world.attach(meeting, world.put("c/one.md", V1_ONE), V1_ONE)
    world.write_notes(meeting, "Second notes")
    world.attach(meeting, world.put("c/two.md", V1_TWO), V1_TWO)
    recorded = world.pairs(meeting)
    assert len(recorded) == 3
    first_notes = recorded[0]["note_version_id"]
    second_transcript = recorded[2]["transcript_id"]
    assert (first_notes, second_transcript) not in {
        (pair["note_version_id"], pair["transcript_id"]) for pair in recorded
    }
    answers: list[bool] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def contend(ready_number: int) -> None:
        try:
            with world.engine.begin() as connection:
                barrier.wait(timeout=10)
                answers.append(
                    SqlMeetingRepository(connection).insert_record_ready_pair(
                        world.mine,
                        meeting,
                        ready_number=ready_number,
                        note_version_id=first_notes,
                        transcript_id=second_transcript,
                        event_id=issue_identifier(IdKind.RECORD_EVENT),
                        recorded_at=NOW,
                    )
                )
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=contend, args=(number,)) for number in (10, 11)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert sorted(answers) == [False, True]
    assert len(world.pairs(meeting)) == 4


def test_concurrent_attaches_of_the_same_bytes_record_one_version_and_one_event(
    world: World,
) -> None:
    meeting = world.meeting(notes="Notes")
    path = world.put("race/t.md", V1_ONE)
    payload = world.attach_payload(meeting, path, V1_ONE)
    service = world.service()
    outcomes: list[str] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def contend() -> None:
        try:
            barrier.wait(timeout=10)
            outcomes.append(world.ok(ATTACH, payload, service=service)["outcome"])
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=contend) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert errors == []
    assert sorted(outcomes) == ["applied", "no_op"]
    assert len(world.transcripts(meeting)) == 1
    assert len(world.record_events(meeting)) == 1
    assert len(world.pairs(meeting)) == 1


# ------------------------------------------------------------------ guards


def test_a_transcript_row_only_ever_retires(world: World) -> None:
    meeting = world.meeting()
    world.attach(meeting, world.put("g/one.md", V1_ONE), V1_ONE)
    (row,) = world.transcripts(meeting)
    where = meeting_transcripts.c.transcript_id == row["transcript_id"]
    same_length = "x" * row["character_count"]
    # Each change passes every CHECK, so only the guard can refuse it: a text
    # rewrite, a retire that also moves the row, and a re-pointed path.
    for values in (
        {"content_text": same_length},
        {"is_current": False, "path": "elsewhere.md"},
        {"is_current": True, "path": "x"},
    ):
        with (
            pytest.raises(DBAPIError, match="meeting_transcripts refuses"),
            world.engine.begin() as connection,
        ):
            connection.execute(update(meeting_transcripts).where(where).values(values))
    with (
        pytest.raises(DBAPIError, match="meeting_transcripts refuses"),
        world.engine.begin() as connection,
    ):
        connection.execute(meeting_transcripts.delete().where(where))
    with world.engine.begin() as connection:
        connection.execute(update(meeting_transcripts).where(where).values(is_current=False))
    with (
        pytest.raises(DBAPIError, match="meeting_transcripts refuses"),
        world.engine.begin() as connection,
    ):
        connection.execute(update(meeting_transcripts).where(where).values(is_current=True))


def test_one_current_version_and_one_digest_per_meeting_are_storage_rules(world: World) -> None:
    meeting = world.meeting()
    world.attach(meeting, world.put("u/one.md", V1_ONE), V1_ONE)
    (row,) = world.transcripts(meeting)
    clone = {**row, "transcript_id": issue_identifier(IdKind.MEETING_TRANSCRIPT)}
    for changes, constraint in (
        ({"version_number": 2, "sha256": "a" * 64}, "one_current_meeting_transcript_per_meeting"),
        ({"version_number": 2, "is_current": False}, "one_meeting_transcript_per_content"),
        (
            {"sha256": "b" * 64, "is_current": False},
            "one_meeting_transcript_version_number_per_meeting",
        ),
    ):
        with (
            pytest.raises(IntegrityError, match=constraint),
            world.engine.begin() as connection,
        ):
            connection.execute(insert(meeting_transcripts).values({**clone, **changes}))


def test_a_ready_pair_row_is_append_only(world: World) -> None:
    meeting = world.meeting(notes="Notes")
    world.attach(meeting, world.put("p/one.md", V1_ONE), V1_ONE)
    where = meeting_record_ready_pairs.c.meeting_id == meeting
    with (
        pytest.raises(DBAPIError, match="meeting_record_ready_pairs refuses"),
        world.engine.begin() as connection,
    ):
        connection.execute(update(meeting_record_ready_pairs).where(where).values(recorded_at=NOW))
    with (
        pytest.raises(DBAPIError, match="meeting_record_ready_pairs refuses"),
        world.engine.begin() as connection,
    ):
        connection.execute(meeting_record_ready_pairs.delete().where(where))
