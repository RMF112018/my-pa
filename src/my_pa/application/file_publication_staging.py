"""The stage-only data plane of bulk publication (BWFP WP3). Nothing composes it yet.

It puts a publication's bytes in private staging and can do nothing else: no
method here, and no ticket it issues, can name a target path, install a file or
ask for an approval. `FilePublicationLedger` decides; this joins it to tickets
and to the byte routes.

* **A ticket** is an ordinary `file_workspace_transfers` row, one for each
  generation. Its id is the item's staging id and the generation, and no staged
  object ever has that name, so a single-file finalize finds nothing to publish
  even if every other check were missing. The token is in one `ISSUED` answer;
  only its digest is stored.
* **Who may write** is the ledger's answer, never the ticket row's alone: the
  publication open, the item receiving, this generation current and unexpired,
  the same creator.
* **One writer.** An append, a completion, a rotation and an inline text each
  hold the staged object (`exclusive_upload`) and ask the ledger only then;
  what changes the item keeps holding until its commit. So a superseded ticket
  cannot write one byte after its successor exists. A rotation never waits for
  a writer: it answers `REFUSED`/`unavailable`, changes nothing, and works once
  that request has ended.
* **Wrong bytes are thrown away.** A complete upload with another digest is
  emptied, so the same ticket can send it again from 0.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Final

from my_pa.application.file_publication import (
    FilePublicationLedger,
    PublicationCreator,
    PublicationUpload,
)
from my_pa.contracts.file_publications import FilePublicationItemRecord, FilePublicationRecord
from my_pa.contracts.ports import (
    FileTransferKind,
    FileTransferState,
    FileWorkspaceBusyError,
    UnitOfWork,
)
from my_pa.domain.common.time import format_rfc3339
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import PublicationRefusal
from my_pa.domain.files.publication_ledger import PublicationLimits, publication_ticket_id
from my_pa.domain.files.transfer import UploadCompletion, mint_ticket_token, transfer_url
from my_pa.domain.files.vocabulary import FilesReason
from my_pa.domain.reports.creator import CreatorKind

__all__ = ["FilePublicationStaging", "PublicationTickets"]

_UPLOAD_ROUTE: Final = "/files/v1/uploads/"
_REMOTE_CLIENT_REF: Final = f"{CreatorKind.REMOTE_CLIENT.value}:"


def _ticket_invalid() -> FilesRefusal:
    return FilesRefusal("ticket", FilesReason.TICKET_INVALID)


class PublicationTickets:
    """The ledger's `StageTickets`: rows of the byte routes' own ticket table."""

    def __init__(self, public_origin: str | None = None) -> None:
        self._public_origin: Final = public_origin

    def issue(
        self,
        unit_of_work: UnitOfWork,
        publication: FilePublicationRecord,
        item: FilePublicationItemRecord,
        *,
        generation: int,
        now: datetime,
        expires_at: datetime,
    ) -> dict[str, str]:
        token, digest = mint_ticket_token()
        transfer_id = publication_ticket_id(item.staged_upload_id, generation)
        root = publication.destination_root
        unit_of_work.file_workspace.create_transfer(
            transfer_id=transfer_id,
            principal_id=publication.owner_principal_id,
            client_ref=publication.client_ref,
            kind=FileTransferKind.UPLOAD,
            workspace_id=publication.workspace_id,
            path=f"{root}/{item.relative_path}" if root else item.relative_path,
            expected_version=item.expected_version,
            preserved_version_id=None,
            declared_size=item.byte_length,
            declared_sha256=item.sha256,
            token_digest=digest,
            created_at=now,
            expires_at=expires_at,
        )
        return {
            "url": transfer_url(_UPLOAD_ROUTE + transfer_id, self._public_origin),
            "token": token,
            "expires_at": format_rfc3339(expires_at),
        }

    def close(
        self,
        unit_of_work: UnitOfWork,
        item: FilePublicationItemRecord,
        *,
        principal_id: str,
        completed: bool,
        now: datetime,
    ) -> None:
        rows = unit_of_work.file_workspace
        transfer_id = publication_ticket_id(item.staged_upload_id, item.generation)
        if completed:
            # A finalized row must say it received what it declared.
            rows.advance_offset(
                transfer_id,
                principal_id=principal_id,
                expected_offset=0,
                new_offset=item.byte_length,
                now=now,
            )
        state = FileTransferState.FINALIZED if completed else FileTransferState.ABORTED
        rows.settle_transfer(transfer_id, principal_id=principal_id, state=state, now=now)


class FilePublicationStaging:
    """See the module docstring. `ledger` was made with `PublicationTickets`."""

    def __init__(
        self, ledger: FilePublicationLedger, *, limits: PublicationLimits | None = None
    ) -> None:
        self._ledger: Final = ledger
        self._cap: Final = (limits or PublicationLimits()).streams_per_batch
        self._streams: Final[dict[str, int]] = {}
        self._counting = threading.Lock()

    def stage(self, creator: PublicationCreator, request: Mapping[str, Any]) -> dict[str, Any]:
        """The contract's `stage.response`. The caller authorized `creator`."""
        items = request["items"]
        if not creator.client_ref.startswith(_REMOTE_CLIENT_REF) and any(
            "request_ticket" in item for item in items
        ):
            # The byte routes serve remote clients only, so it could never be used.
            raise PublicationRefusal("items", "unsupported_transport")
        name = str(request["publication_id"])
        state, results = self._ledger.stage_in(
            creator, name, str(request["manifest_sha256"]), items
        )
        return {"publication_id": name, "state": state, "results": results}

    # ---- the byte routes' side ------------------------------------------------------

    def upload(
        self, principal_id: str, client_ref: str, transfer_id: str
    ) -> PublicationUpload | None:
        return self._ledger.upload(PublicationCreator(principal_id, client_ref), transfer_id)

    def _current(self, upload: PublicationUpload) -> None:
        name = publication_ticket_id(upload.staged_upload_id, upload.generation)
        if self._ledger.upload(upload.creator, name) != upload:
            raise _ticket_invalid()

    @contextmanager
    def _stream(self, upload: PublicationUpload) -> Iterator[None]:
        """One of the publication's streams; `streams_per_batch` of them at a time."""
        name = upload.publication_id
        with self._counting:
            if self._streams.get(name, 0) >= self._cap:
                raise FileWorkspaceBusyError
            self._streams[name] = self._streams.get(name, 0) + 1
        try:
            yield
        finally:
            with self._counting:
                self._streams[name] -= 1
                if not self._streams[name]:
                    del self._streams[name]

    def append(
        self, upload: PublicationUpload, offset: int, chunks: Iterable[bytes], *, limit: int
    ) -> int:
        """Append at `offset` as the only writer, then record what became durable."""
        store = self._ledger.staging_store(upload)
        with self._stream(upload), store.exclusive_upload(upload.staged_upload_id):
            self._current(upload)
            position = store.append_upload(upload.staged_upload_id, offset, chunks, limit=limit)
            answer = self._ledger.record_progress(
                upload.creator,
                upload.publication_id,
                upload.item_id,
                generation=upload.generation,
                received_bytes=position,
            )
        if answer["disposition"] != "RECEIVING":
            raise _ticket_invalid()  # cancelled, expired or idle since the last look
        return position

    def complete(self, upload: PublicationUpload, completion: UploadCompletion) -> dict[str, Any]:
        """Mark the item staged if its bytes are the declared ones; installs nothing."""
        store, name = self._ledger.staging_store(upload), upload.staged_upload_id
        mismatch = FilesRefusal("sha256", FilesReason.DIGEST_MISMATCH)
        with store.exclusive_upload(name):
            self._current(upload)
            if (completion.length, completion.sha256) != (upload.byte_length, upload.sha256):
                raise mismatch
            offset = store.upload_offset(name)
            if offset != upload.byte_length:
                raise mismatch  # bytes are missing; those that came are kept
            # An append that was cut off may have left the last ones unsynced.
            store.append_upload(name, offset, (), limit=offset)
            answer = self._ledger.complete_stage(
                upload.creator, upload.publication_id, upload.item_id, generation=upload.generation
            )
            if answer["disposition"] == "DIGEST_MISMATCH":
                store.restart_upload(name)
                raise mismatch
        if answer["disposition"] != "STAGED":
            raise _ticket_invalid()
        return {
            "publication_id": upload.publication_id,
            "item_id": upload.item_id,
            "disposition": "STAGED",
            "generation": upload.generation,
            "offset": upload.byte_length,
        }
