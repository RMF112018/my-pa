"""What My PA counts as unfinished before the daily briefing (PostgreSQL). Fictional rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, Table, insert, text

from my_pa.contracts.ports import IngestConsumer
from my_pa.infrastructure.persistence.daily_open_work import SqlOpenWork
from my_pa.infrastructure.persistence.tables import (
    capture_jobs,
    communication_mailbox_items,
    communication_messages,
    file_publications,
    file_workspace_transfers,
    ingest_snapshots,
    jobs,
    meeting_history,
    meeting_notebook_reads,
    meeting_transcripts,
    schedule_jobs,
)
from tests.database.test_daily_start import Night, _principal, night

__all__ = ["night"]

pytestmark = pytest.mark.database

NOW = datetime(2027, 2, 9, 8, 6, tzinfo=UTC)
SINCE = datetime(2027, 2, 8, 7, tzinfo=UTC)
SHA = "a" * 64
CLIENT = f"local_principal:gcrt_{'a' * 40}"


class Rows:
    """Rows as the features write them, without the records that they belong to."""

    def __init__(self, engine: Engine, owner: str) -> None:
        self.engine, self.owner, self.count = engine, owner, 0

    def put(self, table: Table, **values: Any) -> None:  # noqa: ANN401
        named = "principal_id" if "principal_id" in table.c else "owner_principal_id"
        with self.engine.begin() as connection:
            connection.execute(text("SET LOCAL session_replication_role = replica"))
            connection.execute(insert(table).values({named: self.owner} | values))

    def name(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}_{self.count:04}{self.owner[-8:]}"

    def job(self, table: Table, target: str, prefix: str, state: str, at: datetime) -> None:
        leased = {"lease_owner": "w", "lease_expires_at": NOW} if state == "running" else {}
        ended = {"dead_lettered_at": at} if state == "failed" else {}
        self.put(
            table,
            operation_id=self.name("op"),
            **{target: self.name(prefix)},
            state=state,
            created_at=at,
            updated_at=at,
            **leased,
            **ended,
        )

    def upload(
        self, *, kind: str = "upload", state: str = "open", minutes: float = 5, lasts: float = 120
    ) -> None:
        at = NOW - timedelta(minutes=minutes)
        down = {"expected_version": f"fv1_{'a' * 64}", "declared_size": 1}
        self.put(
            file_workspace_transfers,
            transfer_id=self.name("fwupl" if kind == "upload" else "fwdnl"),
            client_ref=CLIENT,
            kind=kind,
            workspace_id="mcp",
            path="Harbor/plan.pdf",
            received_bytes=0,
            token_digest=SHA,
            state=state,
            created_at=at,
            expires_at=at + timedelta(minutes=lasts),
            finalized_at=at if state == "finalized" else None,
            **({} if kind == "upload" else down),
        )

    def publication(self, state: str, minutes: float) -> None:
        at = NOW - timedelta(minutes=minutes)
        self.count += 1
        self.put(
            file_publications,
            publication_id=self.name("fwpub"),
            client_ref=CLIENT,
            workspace_id="mcp",
            destination_root="Harbor",
            request_key=f"fpk1_1802160000_{self.count:032x}",
            schema_version=1,
            manifest_sha256=SHA,
            files=1,
            total_bytes=1,
            created_at=at,
            state=state,
            revision=1,
            touched_at=at,
            lease_fence=0,
            settled_at=at if state == "VERIFIED" else None,
        )

    def ink(self, status: str, at: datetime, kind: str = "meeting") -> None:
        daily = {"operating_date": at.date(), "daily_pages": [1]}
        self.put(
            meeting_notebook_reads,
            read_id=self.name("nbrd"),
            **({"meeting_id": self.name("mtg")} if kind == "meeting" else daily),
            source_kind=kind,
            remote_path=f"/TBR/{self.count}",
            notebook_name="Harbor",
            version=1,
            status=status,
            ink_set_sha256=SHA,
            ink_pages=[1],
            page_count=1,
            document_id="d",
            annotations_sha256=SHA,
            created_at=at,
            updated_at=at,
        )

    def mail(self, at: datetime, *providers: str, files: bool | None = True) -> None:
        snapshot, message = self.name("isnp"), self.name("cmsg")
        self.put(
            ingest_snapshots,
            snapshot_id=snapshot,
            ingest_source_id=self.name("isrc"),
            file_sha256=f"{self.count:064x}",
            byte_count=1,
            observed_version_token="v",  # noqa: S106
            first_seen_at=at,
            status="ingested",
            parser_version="p1",
        )
        self.put(
            communication_messages,
            message_id=message,
            mailbox_ref="mbx",
            identity_kind="provider_id_only",
            identity_value=message,
            message_time=at,
            message_time_basis="sent",
            has_attachments=files,
            body_state="empty",
            body_sha256=SHA,
            body_utf8_bytes=0,
            content_type="text",
            search_text_version="v1",
            search_text_basis="none",
            search_text_flags=[],
            text_snapshot_id=snapshot,
            text_record_ordinal=0,
            first_snapshot_id=snapshot,
            latest_snapshot_id=snapshot,
        )
        for provider in providers:
            self.put(
                communication_mailbox_items,
                item_id=self.name("cmitm"),
                message_id=message,
                mailbox_ref="mbx",
                provider_id=provider,
                provider_id_format="mutable",
                first_snapshot_id=snapshot,
            )

    def entry(
        self, at: datetime, *, action: str = "create", outcome: str = "applied", key: str = ""
    ) -> None:
        first = action == "create"
        after = 1 if first or outcome == "no_op" else 2
        self.put(
            meeting_history,
            history_id=self.name("mhst"),
            meeting_id=self.name("mtg"),
            action=action,
            actor="principal",
            outcome=outcome,
            before_version=0 if first else 1,
            after_version=after,
            idempotency_key=key or self.name("seed"),
            request_digest=SHA,
            occurred_at=at,
            recorded_at=at,
        )

    def transcript(self) -> None:
        self.put(
            meeting_transcripts,
            transcript_id=self.name("mtr"),
            meeting_id=self.name("mtg"),
            version_number=1,
            is_current=True,
            workspace_id="mcp",
            path="Meetings/20270208-harbor/transcript.md",
            sha256=SHA,
            size_bytes=1,
            format="timestamped_md_v1",
            utterance_count=1,
            last_offset_seconds=0,
            character_count=1,
            content_text="x",
            attached_by=self.owner,
            attached_at=NOW,
        )


@pytest.fixture
def rows(db_engine: Engine) -> Rows:
    return Rows(db_engine, _principal(db_engine))


def _work(rows: Rows) -> SqlOpenWork:
    return SqlOpenWork(rows.engine, rows.owner)


def test_uploads_that_still_move(rows: Rows) -> None:
    rows.upload()
    # Ended, abandoned, and a download: none of them holds the day.
    rows.upload(state="finalized")
    rows.upload(minutes=61)
    rows.upload(kind="download")
    rows.upload(minutes=20, lasts=20)
    assert _work(rows).uploads(NOW) == 1
    for state in ("OPEN", "SEALED", "APPLYING", "AWAITING_APPROVAL", "VERIFIED"):
        rows.publication(state, 5)
    rows.publication("OPEN", 61)
    assert _work(rows).uploads(NOW) == 4


def test_jobs_of_this_day_and_older_ones(rows: Rows) -> None:
    kinds = (
        (jobs, "enrollment_id", "enr"),
        (capture_jobs, "version_id", "capv"),
        (schedule_jobs, "publication_id", "spub"),
    )
    for table, target, prefix in kinds:
        for state in ("queued", "running", "succeeded", "failed"):
            rows.job(table, target, prefix, state, SINCE)
        rows.job(table, target, prefix, "queued", SINCE - timedelta(seconds=1))
    assert _work(rows).work(SINCE) == (6, 3)


def test_handwriting_that_nobody_has_read(rows: Rows) -> None:
    rows.ink("pending", SINCE)
    rows.ink("pending", SINCE - timedelta(seconds=1))
    rows.ink("transcribed", SINCE)
    work = _work(rows)
    assert work.unread_ink(SINCE, ["meeting"]) == (1, 1)
    assert work.unread_ink(SINCE, ["daily_report"]) == (0, 0)


def test_only_a_new_meeting_moves_the_time_of_the_last_entry(rows: Rows) -> None:
    assert _work(rows).last_meeting_entry() is None
    for minutes in (90, 30, 60):
        rows.entry(NOW - timedelta(minutes=minutes))
    # Later: a prep or a note, which are updates; an update without a change.
    rows.entry(NOW - timedelta(minutes=20), key="prep.run.submit:prun_1", action="update")
    rows.entry(NOW - timedelta(minutes=19), action="update")
    rows.entry(NOW - timedelta(minutes=18), action="update", outcome="no_op")
    assert _work(rows).last_meeting_entry() == NOW - timedelta(minutes=30)
    assert SqlOpenWork(rows.engine, "prn_" + "0" * 32).last_meeting_entry() is None
    rows.entry(NOW - timedelta(minutes=1))
    assert _work(rows).last_meeting_entry() == NOW - timedelta(minutes=1)


def test_transcripts_that_a_meeting_holds(rows: Rows) -> None:
    rows.transcript()
    assert _work(rows).attached([SHA, "b" * 64]) == {SHA}


def test_new_mail_with_attachments_by_every_name_it_has(rows: Rows) -> None:
    rows.mail(SINCE, "AAMk-2", "AAMk-1")
    rows.mail(SINCE - timedelta(seconds=1), "AAMk-old")
    rows.mail(SINCE, "AAMk-none", files=False)
    rows.mail(SINCE, "AAMk-unknown", files=None)
    assert _work(rows).mail_with_files(SINCE) == (("AAMk-1", "AAMk-2"),)


def test_a_look_that_has_not_ended_and_nobody_else_s_work(night: Night, rows: Rows) -> None:
    on = night.source(IngestConsumer.COMMUNICATIONS_EVIDENCE_V2, "mail")
    off = night.source(IngestConsumer.PULSE_CSV_EXPORT, "off", enabled=False)
    for source, minutes, finished in (
        (on, 5, False),
        # It hangs, and no later look has ended: it is not forgotten after an hour.
        (on, 61, False),
        (on, 62, True),
        # Broken off, and followed by one that ended.
        (on, 90, False),
        (off, 5, False),
    ):
        night.poll(source, NOW - timedelta(minutes=minutes), finished=finished)
    work = SqlOpenWork(night.engine, night.mine)
    assert work.looks(SINCE) == 2
    # Nor after a day; one from before the day's own begin is an older story.
    assert work.looks(NOW - timedelta(minutes=61)) == 2
    assert work.looks(NOW - timedelta(minutes=60)) == 1
    # Another principal sees none of it.
    other = _work(rows)
    assert (other.looks(SINCE), other.uploads(NOW), other.work(SINCE)) == (0, 0, (0, 0))
    # And nothing of theirs holds this owner's day.
    rows.upload()
    rows.publication("OPEN", 5)
    rows.job(jobs, "enrollment_id", "enr", "queued", SINCE)
    rows.ink("pending", SINCE)
    rows.mail(SINCE, "AAMk-theirs")
    rows.transcript()
    mine = SqlOpenWork(night.engine, night.mine)
    assert (mine.uploads(NOW), mine.work(SINCE)) == (0, (0, 0))
    assert mine.unread_ink(SINCE, ["meeting"]) == (0, 0)
    assert (mine.mail_with_files(SINCE), mine.attached([SHA])) == ((), frozenset())
