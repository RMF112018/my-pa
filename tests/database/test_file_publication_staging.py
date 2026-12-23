"""The stage-only data plane (BWFP WP3): tickets, byte routes, one writer, no install.

Real HTTP on loopback, a real remote client, PostgreSQL and the real store.
Races are held open with a body that waits, so each order is chosen, not hoped
for. The target and the approval queue are read from disk, not from an answer.
"""

# ruff: noqa: ANN401 - rows, steps and patched calls are of any type
from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import Engine, delete, text, update

from my_pa.application.commands import AbortFileUpload, FinalizeFileUpload
from my_pa.application.errors import DeniedError
from my_pa.application.file_publication import FilePublicationLedger, PublicationCreator
from my_pa.application.file_publication_staging import FilePublicationStaging, PublicationTickets
from my_pa.application.file_transfer import FileTransferAccess
from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.contracts.ports import FileTransferKind, FileWorkspaceBusyError, UnitOfWork
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import PublicationRefusal
from my_pa.domain.files.publication_ledger import (
    PublicationLimits,
    parse_publication_ticket_id,
    publication_ticket_id,
)
from my_pa.domain.files.sdcc_placement import PlacementDeniedError
from my_pa.domain.files.transfer import UploadCompletion
from my_pa.domain.identity.operation import Capability
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.remote_identity import (
    remote_capability_grants,
    remote_clients,
)
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from tests.contract.test_files_transfer_routes import (
    OAUTH_CLIENT,
    PRINCIPAL,
    WORKSPACE,
    Answer,
    Harness,
)
from tests.database.file_publication_harness import (
    CREATOR,
    ROOMY,
    Bench,
    body,
    entry,
    request,
)
from tests.database.file_publication_harness import PRINCIPAL as BENCH_PRINCIPAL

pytestmark = pytest.mark.database

REMOTE = client_ref_of(derive_creator(CreatorKind.REMOTE_CLIENT, OAUTH_CLIENT))
WHO = PublicationCreator(PRINCIPAL, REMOTE)
INVALID = {"error": "denied", "reason": "ticket_invalid"}
MISMATCH = {"error": "conflict", "reason": "digest_mismatch"}
BUSY = {"disposition": "REFUSED", "reason": "unavailable"}
_SCHEMAS = json.loads(
    (Path(__file__).parents[1] / "contract/files_publication/schemas.json").read_text()
)
STAGE_RESPONSE = Draft202012Validator({**_SCHEMAS, "$ref": "#/$defs/stage.response"})
_NUMBER = iter(range(10**9))


class Plane:
    """The HTTP harness with one publication ledger behind its gate."""

    def __init__(self, url: str, root: Path, *, streams: int = 32, **options: Any) -> None:
        self.ahead = timedelta(0)

        def compose(
            space: ComposedFileWorkspace, unit_of_work: Callable[[], UnitOfWork]
        ) -> FilePublicationStaging:
            limits = PublicationLimits(admitting=True, streams_per_batch=streams)
            self.ledger = FilePublicationLedger(
                workspaces=[space],
                unit_of_work=unit_of_work,
                budgets=[ROOMY],
                limits=limits,
                clock=lambda: datetime.now(UTC) + self.ahead,
                tickets=PublicationTickets("https://files.invalid"),
            )
            self.staging = FilePublicationStaging(self.ledger, limits=limits)
            self.store = space.staging_store
            return self.staging

        self.http = Harness(url, root, publications=compose, **options)
        self.root, self.gate = root, self.http.gate
        self.manifests: dict[str, str] = {}

    def begin(self, contents: dict[str, bytes], **more: Any) -> str:
        self.sent = request(
            [entry(path, content, **more) for path, content in contents.items()],
            request_key=f"fpk1_{int(time.time())}_{next(_NUMBER):032x}",
            workspace=WORKSPACE,
        )
        answer = self.ledger.begin(WHO, self.sent)
        self.manifests[answer["publication_id"]] = answer["manifest_sha256"]
        return str(answer["publication_id"])

    def stage(self, publication: str, *items: dict[str, Any]) -> list[dict[str, Any]]:
        answer = self.staging.stage(
            WHO,
            {
                "publication_id": publication,
                "manifest_sha256": self.manifests[publication],
                "items": items,
            },
        )
        STAGE_RESPONSE.validate(answer)
        results: list[dict[str, Any]] = answer["results"]
        return results

    def ticket(
        self, publication: str, item: str, generation: int = 0, **more: Any
    ) -> tuple[str, str]:
        (answer,) = self.stage(publication, wants(item, generation, **more))
        assert answer["disposition"] == "ISSUED", answer
        url = answer["ticket"]["url"]
        assert url.startswith("https://files.invalid/files/v1/uploads/")
        return url.rpartition("/")[2], answer["ticket"]["token"]

    def access(self, upload: str, token: str) -> FileTransferAccess:
        return self.gate.authenticate(FileTransferKind.UPLOAD, upload, f"Bearer {token}")

    def send(
        self, upload: str, token: str, content: bytes, offset: int = 0, *, of: bytes | None = None
    ) -> Answer:
        whole = None if of is None else (hashlib.sha256(of).hexdigest(), len(of))
        return self.http.patch(upload, token, content, offset, complete=whole)

    def item(self, publication: str, item: str) -> dict[str, Any]:
        with self.http.engine.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT * FROM knowledge.file_publication_items "
                    "WHERE publication_id = :p AND item_id = :i"
                ),
                {"p": publication, "i": item},
            )
            return dict(row.mappings().one())

    def transfers(self) -> dict[str, str]:
        with self.http.engine.connect() as connection:
            rows = connection.execute(
                text("SELECT transfer_id, state FROM knowledge.file_workspace_transfers")
            )
            return {row.transfer_id: row.state for row in rows}

    def visible(self) -> dict[str, bytes]:
        """Every file a person would see: the root without the product's own directory."""
        return {
            str(path.relative_to(self.root)): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file() and ".my-pa" not in path.parts
        }

    @contextmanager
    def writing(self, access: FileTransferAccess, first: bytes, offset: int = 0) -> Iterator[Any]:
        """An append that has written `first` and is waiting for its next chunk."""
        began, go, outcome = threading.Event(), threading.Event(), []

        def chunks() -> Iterator[bytes]:
            yield first
            began.set()
            assert go.wait(30)

        def run() -> None:
            try:
                outcome.append(self.gate.append(access, offset, chunks()))
            except BaseException as error:
                outcome.append(error)
                began.set()

        thread = threading.Thread(target=run)
        thread.start()
        assert began.wait(30)
        try:
            yield outcome
        finally:
            go.set()
            thread.join(30)
            assert not thread.is_alive()


def wants(item: str, generation: int = 0, **more: Any) -> dict[str, Any]:
    return {
        "item_id": item,
        "issuance_id": f"issuance-{next(_NUMBER):012d}",
        "expected_generation": generation,
        "request_ticket": True,
        **more,
    }


def inline(item: str, content: bytes, generation: int = 0) -> dict[str, Any]:
    asked = wants(item, generation)
    del asked["request_ticket"]
    return {**asked, "text": content.decode()}


@pytest.fixture
def make(cloned_database_url: str, tmp_path: Path) -> Iterator[Callable[..., Plane]]:
    built: list[Plane] = []

    def build(**options: Any) -> Plane:
        root = tmp_path / "workspace"
        root.mkdir()
        built.append(Plane(cloned_database_url, root, **options))
        return built[-1]

    yield build
    for plane in built:
        plane.http.close()


@pytest.fixture
def plane(make: Callable[..., Plane]) -> Plane:
    return make()


# ---- the whole way, and nothing beyond staging -----------------------------------------


def test_text_chunks_and_an_empty_file_are_staged_and_nothing_is_visible(plane: Plane) -> None:
    big, note = body("big", 300_000), b"caf\xc3\xa9\r\n"
    name = plane.begin({"a/note.md": note, "a/b/big.bin": big, "empty": b""})
    text_answer, big_answer, empty_answer = plane.stage(
        name, inline("a.note.md", note), wants("a.b.big.bin"), wants("empty")
    )
    assert text_answer["disposition"] == "STAGED"
    upload = big_answer["ticket"]["url"].rpartition("/")[2]
    token = big_answer["ticket"]["token"]
    assert plane.send(upload, token, big[:200_000]).status_code == 204
    head = plane.http.head(upload, token)
    assert (head.headers["Upload-Offset"], head.headers["Upload-Length"]) == ("200000", "300000")
    done = plane.send(upload, token, big[200_000:], 200_000, of=big)
    assert (done.status_code, done.json()) == (
        200,
        {
            "publication_id": name,
            "item_id": "a.b.big.bin",
            "disposition": "STAGED",
            "generation": 1,
            "offset": 300_000,
        },
    )
    empty = empty_answer["ticket"]
    assert plane.send(empty["url"].rpartition("/")[2], empty["token"], b"", of=b"").status_code == (
        200
    )
    assert plane.visible() == {}
    assert plane.http.count("knowledge.file_workspace_receipts") == 0
    assert plane.http.count("knowledge.file_workspace_versions") == 0
    assert plane.ledger.finalize(WHO, name, plane.manifests[name])["state"] == "SEALED"
    assert plane.visible() == {}  # a seal schedules the apply; it does not do it


def test_an_approval_workspace_stages_in_its_state_directory_and_asks_for_nothing(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    bench = Bench(migrated_engine, tmp_path)
    staging = FilePublicationStaging(bench.ledger)
    content = body("approval")
    name = bench.begin([entry("one.md", content)], workspace="work")
    answer = staging.stage(
        CREATOR,
        {
            "publication_id": name,
            "manifest_sha256": bench.manifest(name),
            "items": [inline("one.md", content)],
        },
    )
    assert answer["results"][0]["disposition"] == "STAGED"
    assert not list((bench.roots["work"]).rglob("*"))
    held = [path for path in bench.roots["state"].rglob("*") if path.is_file()]
    assert [path.read_bytes() for path in held] == [content]  # the staged bytes, no change record
    with pytest.raises(PublicationRefusal) as caught:  # no local caller can use the byte routes
        staging.stage(
            CREATOR,
            {"publication_id": name, "manifest_sha256": "0" * 64, "items": [wants("one.md")]},
        )
    assert caught.value.code == "unsupported_transport"
    assert CREATOR.principal_id == BENCH_PRINCIPAL


# ---- tickets ------------------------------------------------------------------------------


def test_a_token_is_given_once_and_only_its_digest_is_kept(plane: Plane) -> None:
    name = plane.begin({"a": body("a")})
    asked = wants("a")
    (first,) = plane.stage(name, asked)
    token = first["ticket"]["token"]
    (again,) = plane.stage(name, asked)
    assert again == {
        "index": 0,
        "item_id": "a",
        "disposition": "ALREADY_ISSUED",
        "generation": 1,
        "offset": 0,
    }
    with plane.http.engine.connect() as connection:
        for table in ("file_workspace_transfers", "file_publication_items",
                      "file_publication_issuances", "file_publications"):  # fmt: skip
            rows = connection.execute(text(f"SELECT * FROM knowledge.{table}"))  # noqa: S608
            assert token.removeprefix("gfwtk_") not in str(rows.all())


def test_a_ticket_id_is_no_upload_id_and_no_upload_id_is_a_ticket_id() -> None:
    for _ in range(50):
        plain = issue_identifier(IdKind.FILE_UPLOAD)
        assert parse_publication_ticket_id(plain) is None
        assert parse_publication_ticket_id(publication_ticket_id(plain, 64)) == (plain, 64)
    for generation in (0, 65):
        with pytest.raises(ValueError, match="generation"):
            publication_ticket_id("fwupl_" + "a" * 32, generation)


def test_a_rotation_keeps_the_offset_and_ends_the_old_ticket(plane: Plane) -> None:
    content = body("a", 1000)
    name = plane.begin({"a": content})
    old = plane.ticket(name, "a")
    held = plane.access(*old)
    assert plane.send(*old, content[:400]).status_code == 204
    (fresh,) = plane.stage(name, wants("a", 1))
    assert (fresh["disposition"], fresh["generation"], fresh["offset"]) == ("ISSUED", 2, 400)
    new = fresh["ticket"]["url"].rpartition("/")[2], fresh["ticket"]["token"]
    for answer in (
        plane.send(*old, content[400:], 400, of=content),
        plane.send(old[0], new[1], content[400:], 400),
        plane.send(new[0], old[1], content[400:], 400),
    ):
        assert (answer.status_code, answer.json()) == (401, INVALID)
    assert plane.http.head(*old).status_code == 401
    # One that had passed authentication before the rotation is refused as well.
    with pytest.raises(FilesRefusal, match="ticket"):
        plane.gate.append(held, 400, [content[400:]])
    with pytest.raises(FilesRefusal, match="ticket"):
        plane.gate.complete_publication(
            held, UploadCompletion(sha256=hashlib.sha256(content).hexdigest(), length=1000)
        )
    assert plane.http.head(*new).headers["Upload-Offset"] == "400"
    assert plane.send(*new, content[400:], 400, of=content).status_code == 200
    assert plane.transfers() == {old[0]: "aborted", new[0]: "finalized"}


@pytest.mark.parametrize("asks", ["ticket", "text"])
def test_nothing_replaces_a_ticket_whose_holder_is_sending(plane: Plane, asks: str) -> None:
    content = body("a", 1000)
    name = plane.begin({"a": content, "b": b"b"})
    first = plane.ticket(name, "a")
    asked = wants("a", 1) if asks == "ticket" else inline("a", content, 1)
    with plane.writing(plane.access(*first), content[:400]) as outcome:
        busy, sibling = plane.stage(name, asked, inline("b", b"b"))
        assert {key: busy[key] for key in BUSY} == BUSY
        assert sibling["disposition"] == "STAGED"  # items are answered one by one
        row = plane.item(name, "a")
        assert (row["state"], row["generation"]) == ("receiving", 1)
    assert outcome == [400]
    assert plane.http.head(*first).headers["Upload-Offset"] == "400"
    (now,) = plane.stage(name, asked)  # the very same request, once that one ended
    assert now["disposition"] == ("ISSUED" if asks == "ticket" else "STAGED")
    assert plane.http.head(*first).status_code == 401


@pytest.mark.parametrize("asks", ["ticket", "text"])
def test_an_item_stays_held_until_its_change_is_committed(
    plane: Plane, asks: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer let in before the commit would still read the old generation as current."""
    content = body("a", 1000)
    name = plane.begin({"a": content})
    late, seen = plane.access(*plane.ticket(name, "a")), []
    real = SqlAlchemyUnitOfWork.__exit__

    def leaving(self: Any, *raised: Any) -> Any:
        if not seen:
            seen.append("commit")
            with pytest.raises(FileWorkspaceBusyError):
                plane.gate.append(late, 0, [content])
        return real(self, *raised)

    monkeypatch.setattr(SqlAlchemyUnitOfWork, "__exit__", leaving)
    asked = wants("a", 1) if asks == "ticket" else inline("a", content, 1)
    (answer,) = plane.stage(name, asked)
    assert (seen, answer["disposition"]) == (
        ["commit"],
        "ISSUED" if asks == "ticket" else "STAGED",
    )


def test_a_completion_waits_for_no_writer(plane: Plane) -> None:
    content = body("a", 1000)
    name = plane.begin({"a": content})
    access = plane.access(*plane.ticket(name, "a"))
    whole = UploadCompletion(sha256=hashlib.sha256(content).hexdigest(), length=1000)
    with plane.writing(access, content), pytest.raises(FileWorkspaceBusyError):
        plane.gate.complete_publication(access, whole)
    assert plane.item(name, "a")["state"] == "receiving"
    assert plane.gate.complete_publication(access, whole)["disposition"] == "STAGED"


@pytest.mark.parametrize("ends", ["rotate", "text", "cancel", "expire", "seal"])
def test_an_admitted_request_that_comes_late_changes_nothing(plane: Plane, ends: str) -> None:
    """Authenticated before the end, writing after it: the order a rotation races against."""
    content = body("a", 1000)
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    late = plane.access(*ticket)
    if ends == "rotate":
        plane.ticket(name, "a", 1)
    elif ends == "text":
        plane.stage(name, inline("a", content, 1))
    elif ends == "cancel":
        plane.ledger.cancel(WHO, name)
    elif ends == "expire":
        plane.ahead = timedelta(hours=25)
    else:
        assert plane.send(*ticket, content, of=content).status_code == 200
        assert plane.ledger.finalize(WHO, name, plane.manifests[name])["state"] == "SEALED"
    row = plane.item(name, "a")
    staged = plane.store.upload_digest(row["staged_upload_id"])
    for offset in {0, staged[0]}:
        with pytest.raises(FilesRefusal, match="ticket"):
            plane.gate.append(late, offset, [b"x"])
    assert plane.store.upload_digest(row["staged_upload_id"]) == staged  # its token included
    assert plane.item(name, "a") == row
    assert plane.http.head(*ticket).status_code == 401


def test_a_cancel_while_bytes_arrive_ends_the_upload_and_a_sweep_waits_for_it(
    make: Callable[..., Plane],
) -> None:
    plane = make(stream_recheck_seconds=1e-9)
    content = body("a", 1000)
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    staged = plane.item(name, "a")["staged_upload_id"]
    with plane.writing(plane.access(*ticket), content[:400]) as outcome:
        assert plane.ledger.cancel(WHO, name)["disposition"] == "CANCELLED"
        assert plane.ledger.sweep(PRINCIPAL)["released"] == 0
        assert plane.store.upload_offset(staged) == 400
        assert plane.http.count("knowledge.file_publication_reservations", "state = 'held'") > 0
    assert isinstance(outcome[0], FilesRefusal)
    assert plane.ledger.sweep(PRINCIPAL)["released"] > 0
    assert plane.http.count("knowledge.file_publication_reservations", "state = 'held'") == 0
    with pytest.raises(FilesRefusal, match="upload_id"):
        plane.store.upload_offset(staged)


def test_a_revoked_client_is_refused_and_stopped_mid_body(make: Callable[..., Plane]) -> None:
    plane = make(stream_recheck_seconds=1e-9)
    content = body("a", 1000)
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    access = plane.access(*ticket)

    def chunks() -> Iterator[bytes]:
        yield content[:400]
        with plane.http.engine.begin() as connection:
            connection.execute(update(remote_clients).values(enabled=False, writes_enabled=False))
        yield content[400:]

    with pytest.raises(DeniedError):
        plane.gate.append(access, 0, chunks())
    assert plane.store.upload_offset(access.staged_upload_id) == 400
    assert plane.send(*ticket, content[400:], 400).status_code == 403


def test_completing_needs_the_grant_a_single_upload_needs(plane: Plane) -> None:
    content = body("a")
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    assert plane.send(*ticket, content).status_code == 204
    with plane.http.engine.begin() as connection:
        connection.execute(
            delete(remote_capability_grants).where(
                remote_capability_grants.c.capability == Capability.FILES_UPLOAD_FINALIZE.value
            )
        )
    answer = plane.send(*ticket, b"", len(content), of=content)
    assert (answer.status_code, answer.json()) == (403, {"error": "denied", "reason": None})
    assert plane.item(name, "a")["state"] == "receiving"


# ---- no way from a batch member to a file --------------------------------------------------


def test_single_file_operations_cannot_finalize_or_abort_a_member(plane: Plane) -> None:
    content = body("a")
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    assert plane.send(*ticket, content).status_code == 204
    before = plane.item(name, "a")
    digest = hashlib.sha256(content).hexdigest()
    for upload in (ticket[0], before["staged_upload_id"]):
        for command in (
            FinalizeFileUpload(
                workspace_id=WORKSPACE,
                upload_id=upload,
                length=len(content),
                sha256=digest,
                idempotency_key=issue_identifier(IdKind.CORRELATION),
            ),
            AbortFileUpload(
                workspace_id=WORKSPACE,
                upload_id=upload,
                idempotency_key=issue_identifier(IdKind.CORRELATION),
            ),
        ):
            envelope = plane.http.invoke(command)
            assert envelope.error is not None
            assert envelope.error.code.value == "not_found"
    with pytest.raises(FilesRefusal, match="ticket"):
        plane.gate.finalize(
            plane.access(*ticket), UploadCompletion(sha256=digest, length=len(content))
        )
    assert plane.item(name, "a") == before
    assert plane.visible() == {}
    assert plane.send(*ticket, b"", len(content), of=content).status_code == 200


def test_without_the_feature_its_tickets_open_nothing(plane: Plane) -> None:
    ticket = plane.ticket(plane.begin({"a": body("a")}), "a")
    plane.gate._publications = None  # type: ignore[misc]
    assert plane.http.head(*ticket).status_code == 401
    assert plane.send(*ticket, body("a")).status_code == 401


def test_another_client_or_a_reused_name_finds_no_item(plane: Plane) -> None:
    upload, _token = plane.ticket(plane.begin({"a": body("a")}), "a")
    other = client_ref_of(derive_creator(CreatorKind.REMOTE_CLIENT, "another-client"))
    assert plane.staging.upload(PRINCIPAL, REMOTE, upload) is not None
    assert plane.staging.upload(PRINCIPAL, other, upload) is None
    assert plane.staging.upload("prn_filepublication09", REMOTE, upload) is None
    assert plane.staging.upload(PRINCIPAL, REMOTE, upload[:-2] + "02") is None


# ---- bytes ----------------------------------------------------------------------------------


def test_wrong_bytes_are_thrown_away_and_the_same_ticket_sends_them_again(plane: Plane) -> None:
    content = body("a", 1000)
    name = plane.begin({"a": content})
    asked = wants("a")
    (issued,) = plane.stage(name, asked)
    ticket = issued["ticket"]["url"].rpartition("/")[2], issued["ticket"]["token"]
    assert plane.send(*ticket, b"x" * 1000).status_code == 204
    wrong = plane.send(*ticket, b"", 1000, of=content)
    assert (wrong.status_code, wrong.json()) == (409, MISMATCH)
    assert plane.http.head(*ticket).headers["Upload-Offset"] == "0"
    (replayed,) = plane.stage(name, asked)
    assert (replayed["disposition"], replayed["offset"]) == ("ALREADY_ISSUED", 0)
    assert plane.send(*ticket, content[:400]).status_code == 204  # fewer than the row counted
    (fresh,) = plane.stage(name, wants("a", 1))
    assert fresh["offset"] == 400
    new = fresh["ticket"]["url"].rpartition("/")[2], fresh["ticket"]["token"]
    assert plane.send(*new, content[400:], 400, of=content).status_code == 200
    assert plane.ledger.finalize(WHO, name, plane.manifests[name])["state"] == "SEALED"


def test_a_completion_that_is_short_or_says_something_else_keeps_the_bytes(plane: Plane) -> None:
    content = body("a", 1000)
    ticket = plane.ticket(plane.begin({"a": content}), "a")
    short = plane.send(*ticket, content[:400], of=content)
    assert (short.status_code, short.json()) == (409, MISMATCH)
    assert plane.http.head(*ticket).headers["Upload-Offset"] == "400"
    other = plane.send(*ticket, content[400:], 400, of=content + b"y")
    assert (other.status_code, other.json()) == (409, MISMATCH)
    assert plane.send(*ticket, b"", 1000, of=content).status_code == 200


def test_more_than_was_declared_is_refused_and_leaves_what_was_there(plane: Plane) -> None:
    content = body("a", 1000)
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    assert plane.send(*ticket, content + b"x").status_code == 413
    assert plane.send(*ticket, content).status_code == 204
    staged = plane.store.upload_digest(plane.item(name, "a")["staged_upload_id"])
    with pytest.raises(FilesRefusal, match="body"):  # no declared length to judge first
        plane.gate.append(plane.access(*ticket), 1000, [b"x"])
    assert plane.store.upload_digest(plane.item(name, "a")["staged_upload_id"]) == staged


def test_a_wrong_offset_names_the_right_one(plane: Plane) -> None:
    content = body("a", 1000)
    ticket = plane.ticket(plane.begin({"a": content}), "a")
    plane.send(*ticket, content[:400])
    answer = plane.send(*ticket, content, 0)
    assert (answer.status_code, answer.headers["Upload-Offset"]) == (409, "400")


# ---- sharing the routes ------------------------------------------------------------------------


@contextmanager
def _open_patch(plane: Plane, upload: str, token: str, length: int) -> Iterator[None]:
    """A PATCH that has sent its headers and one byte, and holds its slot."""
    connection = http.client.HTTPConnection("127.0.0.1", plane.http.client.port, timeout=30)
    connection.putrequest("PATCH", f"/files/v1/uploads/{upload}")
    for header, value in (
        ("Authorization", f"Bearer {token}"),
        ("Upload-Offset", "0"),
        ("Content-Length", str(length)),
    ):
        connection.putheader(header, value)
    connection.endheaders()
    connection.send(b"x")
    staged = (parse_publication_ticket_id(upload) or (upload, 0))[0]
    until = time.monotonic() + 20
    while plane.store.upload_offset(staged) < 1:
        assert time.monotonic() < until
        time.sleep(0.01)
    try:
        yield
    finally:
        connection.close()


def test_a_busy_batch_leaves_a_slot_for_ordinary_uploads(make: Callable[..., Plane]) -> None:
    plane = make(max_concurrent=2)
    name = plane.begin({"a": body("a"), "b": body("b")})
    first, second = plane.ticket(name, "a"), plane.ticket(name, "b")
    single = plane.http.begin_upload("single.bin")
    with _open_patch(plane, *first, 64):
        refused = plane.send(*second, body("b"))
        assert (refused.status_code, refused.headers["Retry-After"]) == (503, "1")
        whole = (hashlib.sha256(b"one").hexdigest(), 3)
        assert plane.http.patch(*single, b"one", 0, complete=whole).status_code == 200
    assert plane.visible() == {"single.bin": b"one"}


def test_a_publication_has_its_own_stream_cap(make: Callable[..., Plane]) -> None:
    plane = make(streams=1)
    name = plane.begin({"a": body("a"), "b": body("b")})
    other = plane.begin({"c": body("c")})
    (upload, token), second = plane.ticket(name, "a"), plane.ticket(name, "b")
    third = plane.ticket(other, "c")
    with plane.writing(plane.access(upload, token), body("a")[:1]):
        answer = plane.send(*second, body("b"))
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
        assert plane.send(*third, body("c")).status_code == 204
    assert plane.send(*second, body("b")).status_code == 204


def test_the_hold_is_between_processes_and_ends_with_its_holder(tmp_path: Path) -> None:
    store = FilesystemFileWorkspaceStore(tmp_path, disk_reserve_bytes=0)
    name = issue_identifier(IdKind.FILE_UPLOAD)
    store.begin_upload(name, publication=True)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore\n"
        "store = FilesystemFileWorkspaceStore(Path(sys.argv[1]), disk_reserve_bytes=0)\n"
        "with store.exclusive_upload(sys.argv[2]):\n"
        "    print('held', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    child = subprocess.Popen(  # noqa: S603 - this interpreter, fixed text
        [sys.executable, "-c", script, str(tmp_path), name],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")},
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == "held\n"
        with pytest.raises(FileWorkspaceBusyError), store.exclusive_upload(name):
            pass
    finally:
        child.kill()
        child.communicate(timeout=30)
    with store.exclusive_upload(name):
        pass
    plain = issue_identifier(IdKind.FILE_UPLOAD)
    store.begin_upload(plain)
    for refused in (lambda: store.exclusive_upload(plain).__enter__(),
                    lambda: store.restart_upload(plain)):  # fmt: skip
        with pytest.raises(FilesRefusal, match="upload_id"):
            refused()


# ---- what a completion relies on -----------------------------------------------------------


@contextmanager
def _synced(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[int, int]]]:
    """The inode and size of each file at the moment it was really synced."""
    seen: list[tuple[int, int]] = []
    real = os.fsync

    def fsync(descriptor: int) -> None:
        real(descriptor)
        status = os.fstat(descriptor)
        seen.append((status.st_ino, status.st_size))

    with monkeypatch.context() as patched:
        patched.setattr(os, "fsync", fsync)
        yield seen


def _staged_file(root: Path) -> Path:
    (path,) = (root / ".my-pa" / "staging").glob("*.publication")
    return path


def test_the_bytes_are_synced_before_the_item_is_recorded_staged(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An append that was cut off leaves bytes that only the completion makes durable."""
    content = body("a", 1000)
    name = plane.begin({"a": content})
    access = plane.access(*plane.ticket(name, "a"))
    staged = _staged_file(plane.root)
    staged.write_bytes(content)  # there, and never synced
    before: list[tuple[int, int]] = []
    real = FilePublicationLedger.complete_stage
    with _synced(monkeypatch) as seen:

        def complete(*arguments: Any, **named: Any) -> Any:
            before.extend(seen)
            return real(*arguments, **named)

        monkeypatch.setattr(FilePublicationLedger, "complete_stage", complete)
        whole = UploadCompletion(sha256=hashlib.sha256(content).hexdigest(), length=1000)
        assert plane.gate.complete_publication(access, whole)["disposition"] == "STAGED"
    assert (staged.stat().st_ino, 1000) in before


def test_a_cancel_during_the_final_check_wins(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bytes are read outside any transaction, so the item is asked about again after."""
    content = body("a", 1000)
    name = plane.begin({"a": content})
    ticket = plane.ticket(name, "a")
    assert plane.send(*ticket, content).status_code == 204
    real, ended = FilesystemFileWorkspaceStore.upload_digest, []

    def digest(self: Any, upload_id: str) -> Any:
        read = real(self, upload_id)
        ended.append(plane.ledger.cancel(WHO, name)["disposition"])
        return read

    with monkeypatch.context() as patched:
        patched.setattr(FilesystemFileWorkspaceStore, "upload_digest", digest)
        late = plane.send(*ticket, b"", 1000, of=content)
    assert (late.status_code, late.json()) == (401, INVALID)
    assert ended == ["CANCELLED"]
    row = plane.item(name, "a")
    assert (row["state"], row["staged_version"]) == ("cancelled", None)
    assert "finalized" not in plane.transfers().values()
    assert plane.visible() == {}


def _held_publication(root: Path) -> tuple[FilesystemFileWorkspaceStore, str, Path]:
    store = FilesystemFileWorkspaceStore(root, disk_reserve_bytes=0)
    name = issue_identifier(IdKind.FILE_UPLOAD)
    store.begin_upload(name, publication=True)
    store.append_upload(name, 0, [b"wrong bytes"], limit=100)
    return store, name, _staged_file(root)


def test_emptying_a_staged_object_is_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a power loss could bring back bytes the client was told are gone."""
    store, name, staged = _held_publication(tmp_path)
    with _synced(monkeypatch) as seen:
        store.restart_upload(name)
    assert (staged.stat().st_ino, 0) in seen


def test_an_object_with_a_second_name_is_never_emptied(tmp_path: Path) -> None:
    store, name, staged = _held_publication(tmp_path)
    elsewhere = tmp_path / "somebody's"
    os.link(staged, elsewhere)
    with pytest.raises(FilesRefusal, match="upload_id"):
        store.restart_upload(name)
    assert elsewhere.read_bytes() == b"wrong bytes"


@pytest.mark.parametrize("now", ["another-object", "nothing"])
def test_a_hold_on_an_object_that_lost_its_name_is_no_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: str
) -> None:
    """The lock is on the object. Two holders of one name would both be the only writer."""
    store, name, staged = _held_publication(tmp_path)
    real = fcntl.flock

    def flock(descriptor: int, operation: int) -> None:
        if now == "nothing":
            staged.unlink()
        else:
            (tmp_path / "new").write_bytes(b"")
            (tmp_path / "new").replace(staged)
        real(descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", flock)
    refused = FilesRefusal if now == "nothing" else FileWorkspaceBusyError
    with pytest.raises(refused), store.exclusive_upload(name):
        pytest.fail("held an object nobody else can find")


# ---- begin: what a single-file write would have been refused --------------------------------


def test_begin_refuses_a_replace_of_a_version_that_is_not_current(plane: Plane) -> None:
    current = plane.http.write("a.md", "one")["entry"]["version"]
    plane.http.write("a.md", "two", version=current)
    with pytest.raises(PublicationRefusal) as caught:
        plane.begin({"a.md": b"three"}, intent="replace", expected_version=current)
    assert (caught.value.code, caught.value.field) == ("version_conflict", "expected_version")
    assert plane.http.count("knowledge.file_publications") == 0


def test_begin_applies_the_placement_policy_to_files_and_new_directories(plane: Plane) -> None:
    asked: list[tuple[str, bool]] = []

    class Gate:
        def admit_create(
            self, path: str, *, is_directory: bool, expected_version: str | None = None
        ) -> str:
            asked.append((path, is_directory))
            if path == self.denied:
                raise PlacementDeniedError("synthetic")
            return "ALLOWED"

        denied = ""

    gate, space = Gate(), plane.ledger._spaces[WORKSPACE]
    object.__setattr__(space, "sdcr_placement_gate", gate)
    for denied in ("new", "new/deep", "new/deep/a.md"):
        gate.denied = denied
        with pytest.raises(PublicationRefusal) as caught:
            plane.begin({"new/deep/a.md": b"a"})
        assert caught.value.code == "invalid_path"
    assert plane.http.count("knowledge.file_publications") == 0
    asked.clear()
    gate.denied = ""
    plane.begin({"new/deep/a.md": b"a"})
    assert asked == [("new", True), ("new/deep", True), ("new/deep/a.md", False)]
